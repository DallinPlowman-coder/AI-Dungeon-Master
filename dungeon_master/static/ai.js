"use strict";
const aq = (selector) => document.querySelector(selector);
const aesc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[char]));
let aiCampaign = null, modelLoad = 0, aiSaving = false;
async function aiRequest(url, options = {}) {
  const response = await fetch(url, options), data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The connection could not be saved. Check your entries and try again.");
  return data;
}
const aiWrite = (url, data, method = "POST") => aiRequest(url, {method, headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)});
function aiNotice(message, error = false) { aq("#ai-notice").textContent = message; aq("#ai-notice").classList.toggle("error", error); aq("#ai-notice").hidden = false; }
async function connections() {
  const data = await aiRequest("/api/ai/connections");
  aq("#connection-list").innerHTML = data.connections.map((item) => `<article class="connection-card"><span class="section-index">${item.id === "chatgpt" ? "YOUR SUBSCRIPTION" : item.id === "claude" ? "OPTIONAL API CONNECTION" : "ON THIS COMPUTER"}</span><h3>${aesc(item.name)}</h3><div class="connection-state">${item.id === "ollama" ? "Local model server" : item.connected ? `${aesc(item.account || "Connected")}${item.id === "chatgpt" && !item.plan_enabled ? " · plan access not enabled" : ""}` : "Not connected"}</div><p class="connection-access">${aesc(item.access)}</p><p>${aesc(item.notice)}</p>${item.id === "chatgpt" ? `<div class="connection-actions"><button id="connect-chatgpt" class="game-button" type="button">Continue with ChatGPT</button>${item.connected ? '<button type="button" class="text-button" data-disconnect="chatgpt">Disconnect</button>' : ""}</div>` : item.id === "claude" ? `<details><summary>${item.connected ? "Replace API key" : "Connect an API key"}</summary><form id="claude-connection"><label>Anthropic API key<input type="password" id="claude-key" autocomplete="off" required minlength="10" maxlength="500" placeholder="Your own API key"></label><label>Workspace ID (if your key requires it)<input id="claude-workspace" autocomplete="off" maxlength="160" placeholder="wrkspc_…"></label><p class="ai-help">Requests use Anthropic API billing. This does not use your Claude subscription allowance.</p><button type="submit" class="secondary-button">Verify &amp; save key</button></form></details>${item.connected ? '<button type="button" class="text-button" data-disconnect="claude">Disconnect</button>' : ""}` : '<a href="https://ollama.com/download" target="_blank" rel="noopener" class="text-link">Set up Ollama ↗</a>'}</article>`).join("");
}
function planState() {
  const provider = aiCampaign?.ai?.provider, cloud = provider && provider !== "ollama";
  aq("#cloud-plan-consent").hidden = !cloud;
  aq("#ai-plan-status").textContent = aiCampaign ? `Plan: ${aiCampaign.plan_status}. Saved model: ${aiCampaign.ai?.model || "default local planner"}.` : "Choose a campaign first.";
  aq("#ai-generate-plan").disabled = !aiCampaign || aiSaving || ["queued", "reading", "synthesizing"].includes(aiCampaign.plan_status) || Boolean(cloud && !aq("#allow-cloud-plan").checked);
}
async function chooseCampaign() {
  const id = aq("#ai-campaign").value;
  aiCampaign = null; ++modelLoad; aq("#ai-provider").disabled = true; aq("#ai-model").disabled = true; aq("#save-ai-model").disabled = true; planState();
  if (!id) { aq("#return-to-campaign").hidden = true; return; }
  let saved;
  try { saved = await aiRequest(`/api/campaigns/${id}`); }
  catch (error) { if (aq("#ai-campaign").value === id) aq("#ai-model-notice").textContent = error.message; throw error; }
  if (aq("#ai-campaign").value !== id) return;
  aiCampaign = saved; localStorage.setItem("dm-ai-campaign", id);
  aq("#return-to-campaign").href = `/campaigns?campaign=${encodeURIComponent(id)}`; aq("#return-to-campaign").hidden = false;
  aq("#ai-provider").value = saved.ai?.provider || "";
  aq("#ai-provider").disabled = false;
  aq("#allow-cloud-plan").checked = false; planState();
  await loadModels(saved.ai?.model || "");
}
async function loadModels(selected = "") {
  const load = ++modelLoad, provider = aq("#ai-provider").value;
  aq("#ai-model").disabled = true; aq("#save-ai-model").disabled = true;
  aq("#ai-model-notice").classList.remove("error");
  if (!provider) {
    aq("#ai-model").innerHTML = '<option value="">No model · manual journal</option>';
    aq("#ai-model-notice").textContent = "Journal mode saves your entries without contacting an AI.";
    aq("#save-ai-model").disabled = !aiCampaign || aiSaving; return;
  }
  aq("#ai-model").innerHTML = '<option value="">Loading available models…</option>';
  aq("#ai-model-notice").textContent = "Checking the models available to this connection…";
  try {
    const {models} = await aiRequest(`/api/ai/${provider}/models`);
    if (load !== modelLoad) return;
    aq("#ai-model").innerHTML = '<option value="">Choose a model</option>' + models.map((model) => `<option value="${aesc(model.id)}">${aesc(model.name)}</option>`).join("");
    aq("#ai-model").disabled = !models.length;
    if (models.some((m) => m.id === selected)) aq("#ai-model").value = selected;
    aq("#ai-model-notice").textContent = !models.length ? "No available models. Check your account or install a local model first." : provider === "claude" ? "This selection uses Anthropic API billing when you play or generate a plan." : provider === "chatgpt" ? "Uses your ChatGPT plan allowance. Review app limits in ChatGPT Settings → Usage." : "Uses a model installed on this computer. Books stay local.";
    aq("#save-ai-model").disabled = !aiCampaign || !aq("#ai-model").value || aiSaving;
  } catch (error) { if (load === modelLoad) { aq("#ai-model").innerHTML = '<option value="">Connection needed</option>'; aq("#ai-model-notice").textContent = error.message; aq("#ai-model-notice").classList.add("error"); } }
}
aq("#connection-list").addEventListener("click", async (event) => {
  const connect = event.target.closest("#connect-chatgpt"), disconnect = event.target.closest("[data-disconnect]");
  if (!connect && !disconnect) return;
  const button = connect || disconnect; button.disabled = true;
  try {
    if (connect) { const data = await aiWrite("/api/ai/chatgpt/connect", {}); location.assign(data.authorization_url); }
    else { const result = await aiRequest(`/api/ai/${disconnect.dataset.disconnect}/connection`, {method:"DELETE"}); aiNotice(result.message, !result.revocation_confirmed); await connections(); await loadModels(); }
  } catch (error) { aiNotice(error.message, true); button.disabled = false; }
});
aq("#connection-list").addEventListener("submit", async (event) => {
  if (event.target.id !== "claude-connection") return;
  event.preventDefault(); const button = event.submitter; button.disabled = true;
  const key = aq("#claude-key").value.trim(), workspace = aq("#claude-workspace").value.trim();
  try { await aiWrite("/api/ai/claude/connect", {api_key:key, workspace_id:workspace}, "PUT"); aq("#claude-key").value = ""; await connections(); await loadModels(); aiNotice("Claude API connection saved on this device."); }
  catch (error) { aq("#claude-key").value = ""; aiNotice(error.message, true); button.disabled = false; }
});
aq("#ai-campaign").addEventListener("change", () => chooseCampaign().catch((e) => aiNotice(e.message, true)));
aq("#ai-provider").addEventListener("change", () => loadModels());
aq("#ai-model").addEventListener("change", () => aq("#save-ai-model").disabled = !aiCampaign || !aq("#ai-model").value || aiSaving);
aq("#allow-cloud-plan").addEventListener("change", planState);
aq("#campaign-ai-form").addEventListener("submit", async (event) => {
  event.preventDefault(); if (!aiCampaign || aiSaving) return;
  const id = aiCampaign.id; aiSaving = true; aq("#save-ai-model").disabled = true;
  try {
    await aiWrite(`/api/campaigns/${id}/ai`, {provider:aq("#ai-provider").value || null, model:aq("#ai-model").value, expected_revision:aiCampaign.ai?.revision || 0}, "PUT");
    await chooseCampaign(); aiNotice("Campaign model saved. Your existing story is ready to continue.");
  } catch (error) { aiNotice(error.message, true); }
  finally { aiSaving = false; aq("#save-ai-model").disabled = !aiCampaign || Boolean(aq("#ai-provider").value && !aq("#ai-model").value); planState(); }
});
aq("#ai-generate-plan").addEventListener("click", async () => {
  if (!aiCampaign || aiSaving) return;
  aiSaving = true; planState();
  try { await aiWrite(`/api/campaigns/${aiCampaign.id}/plan`, {allow_cloud:aq("#allow-cloud-plan").checked}); await chooseCampaign(); aiNotice("Campaign planning started with the saved model. You can return to the adventure while it reads."); }
  catch (error) { aiNotice(error.message, true); }
  finally { aiSaving = false; planState(); }
});
(async () => {
  try {
    const params = new URLSearchParams(location.search);
    if (params.get("chatgpt")) { aiNotice(params.get("chatgpt") === "connected" ? "ChatGPT connected. Choose a campaign and an available model below." : params.get("message") || "ChatGPT sign-in did not finish.", params.get("chatgpt") !== "connected"); history.replaceState(null, "", "/ai"); }
    await connections();
    const {campaigns} = await aiRequest("/api/campaigns");
    aq("#ai-campaign").innerHTML = '<option value="">Choose a campaign</option>' + campaigns.map((c) => `<option value="${c.id}">${aesc(c.name)}</option>`).join("");
    const id = params.get("campaign") || localStorage.getItem("dm-ai-campaign");
    if (campaigns.some((c) => c.id === id)) { aq("#ai-campaign").value = id; await chooseCampaign(); }
    if (!campaigns.length) aiNotice("Create a campaign from Home, then choose its AI model here.");
  } catch (error) { aiNotice(error.message, true); }
})();
