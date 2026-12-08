"use strict";
let dmTurnBusy = false, dmModeCampaign = null;
function renderDMComposer() {
  if (!current) return;
  if (dmModeCampaign !== current.id) {
    dmModeCampaign = current.id;
    q("#table-mode").value = localStorage.getItem(`dm-play-mode:${current.id}`) || (current.ai?.provider ? "play" : "journal");
    try {
      const pending = JSON.parse(sessionStorage.getItem(`dm-pending:${current.id}`) || "null");
      if (pending && !q("#table-entry").value) { tableEntryPending = pending; q("#table-entry").value = pending.text; }
    } catch { /* A malformed draft never prevents opening a campaign. */ }
  }
  const play = q("#table-mode").value === "play", chosen = current.ai?.provider;
  const busy = dmTurnBusy || Boolean(current.ai?.busy);
  q("#campaign-ai-link").href = `/ai?campaign=${current.id}`;
  q("#campaign-ai-link").textContent = chosen ? "AI model ↗" : "Choose AI ↗";
  q("#campaign-ai-link").title = chosen ? `${chosen}: ${current.ai.model}` : "Connect an AI and choose this campaign's model";
  q("#table-entry").maxLength = play ? 4000 : 12000;
  q("#table-entry").placeholder = play ? "What do you do? Speak, explore, or try something unexpected…" : "Write your next chapter…";
  q("#table-entry-label").textContent = play ? "Your action for the AI Dungeon Master" : "Write a campaign journal entry";
  q(".composer-send").setAttribute("aria-label", play ? "Send action to Dungeon Master" : "Save journal entry");
  q(".composer-send").disabled = busy || (play && (!chosen || Boolean(current.ai?.awaiting_roll_id)));
  q("#composer-caption-mode").textContent = play ? chosen ? `AI DM · ${current.ai.model}` : "Choose an AI model to start playing." : "Journal mode · Entries save to your campaign log.";
  q("#table-story-mode").textContent = play ? "AI Dungeon Master" : "Campaign journal";
  q("#dm-turn-status").textContent = busy ? "Your DM is thinking… This turn will save when the full response is ready." : "";
  q("#dm-turn-status").hidden = !busy;
  q("#dm-play-limit").hidden = !play;
  const roll = current.rolls?.find((r) => r.id === current.ai?.awaiting_roll_id);
  q("#continue-dm-roll").hidden = !play || Boolean(current.roller) || roll?.status !== "rolled";
  q("#continue-dm-roll").disabled = busy || !chosen;
}
q("#table-mode").addEventListener("change", () => { if (current) localStorage.setItem(`dm-play-mode:${current.id}`, q("#table-mode").value); renderDMComposer(); });
async function sendDMMessage(text, rollId = null) {
  if (!current || dmTurnBusy) return;
  const campaignId = current.id, input = q("#table-entry");
  if (!tableEntryPending || tableEntryPending.text !== text || tableEntryPending.campaignId !== campaignId || tableEntryPending.rollId !== rollId) {
    tableEntryPending = {key:crypto.randomUUID(), text, campaignId, rollId};
  }
  const pending = tableEntryPending;
  sessionStorage.setItem(`dm-pending:${campaignId}`, JSON.stringify(pending));
  dmTurnBusy = true; renderDMComposer();
  try {
    await write(`/api/campaigns/${campaignId}/play`, {message:text, roll_id:rollId, idempotency_key:pending.key});
    sessionStorage.removeItem(`dm-pending:${campaignId}`);
    if (current?.id === campaignId) {
      if (input.value.trim() === text) input.value = "";
      tableEntryPending = null; await loadCampaign(campaignId);
      q("#story-feed").scrollTop = q("#story-feed").scrollHeight;
    }
  } catch (error) {
    announce(error.message, true);
    if (current?.id === campaignId) { try { await loadCampaign(campaignId); } catch { /* Keep the original actionable error. */ } }
  } finally { dmTurnBusy = false; renderDMComposer(); }
}
q("#continue-dm-roll").addEventListener("click", () => sendDMMessage("", current?.ai?.awaiting_roll_id));
if (current) renderDMComposer();
