"use strict";

let roller = null, rollerCampaign = null, rollerBusy = false;
let physical = false, choosingDie = false, soundContext;
const rollerDialog = q("#dice-dialog");
const reducedDiceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const dieArt = '<svg viewBox="0 0 200 220" aria-hidden="true"><path class="die-solid" d="m100 10 83 48v101l-83 49-83-49V58Z"/><path class="die-facets" d="m100 10-43 72 43 126 43-126L17 58l83 150 83-150L57 82h86L17 159h166L100 10"/><path class="die-center" d="m57 82 86 0-43 77Z"/></svg>';

function renderDice() {
  if (!current || rollerBusy) return;
  const next = current.roller;
  const campaignChanged = rollerCampaign !== current.id;
  if (campaignChanged || next?.id !== roller?.id) {
    physical = false;
    choosingDie = false;
    q("#dice-error").hidden = true;
  }
  const changed = campaignChanged || JSON.stringify(roller) !== JSON.stringify(next);
  roller = next;
  rollerCampaign = current.id;
  if (changed || Boolean(next) !== rollerDialog.open) paintRoller();
}

function paintRoller() {
  if (!roller) {
    if (rollerDialog.open) rollerDialog.close();
    return;
  }
  const open = rollerDialog.open;
  const previousFocus = document.activeElement;
  const result = roller.result;
  const faces = result?.faces ?? (result ? [result.value] : []);
  const count = roller.mode === "normal" ? 1 : 2;
  const kept = faces.indexOf(result?.value);
  const critical = roller.kind === "attack_roll" && result?.value === 20;
  const miss = roller.kind === "attack_roll" && result?.value === 1;
  q("#dice-title").textContent = roller.label;
  q("#dice-target").textContent = `${roller.kind === "attack_roll" ? "Armor Class" : "Difficulty Class"} ${roller.target}`;
  q("#dice-reason").textContent = roller.reason;
  q("#dice-mode").hidden = count === 1;
  q("#dice-mode").textContent = roller.mode;
  q("#dice-stage").classList.toggle("natural-twenty", critical);
  q("#dice-stage").innerHTML = Array.from({length: count}, (_, index) => {
    const selectable = result ? choosingDie && !physical : !physical;
    const face = faces[index] ?? "◆";
    const body = `${dieArt}<span>${face}</span>`;
    const classes = `die-body${result ? index === kept ? " kept" : " discarded" : ""}`;
    if (!selectable) return `<div class="${classes}" aria-label="Die ${index + 1}: ${face}">${body}</div>`;
    const label = result ? `Reroll die ${index + 1}, showing ${face}` : "Roll d20";
    return `<button type="button" class="${classes}" data-die="${index}" aria-label="${label}">${body}</button>`;
  }).join("");
  q("#dice-chips").innerHTML = roller.breakdown.map(({label, value}) =>
    `<span>${value >= 0 ? "+" : "−"}${Math.abs(value)} ${esc(label)}</span>`).join("");
  const outcome = critical ? "Critical hit" : miss ? "Automatic miss" : result?.succeeded ? "Success" : "Failure";
  q("#dice-result").dataset.outcome = result ? result.succeeded ? "success" : "failure" : "";
  q("#dice-result").innerHTML = result
    ? `<strong>${result.total}</strong> <span>${outcome}</span>`
    : physical ? "Enter your d20 faces." : "Click a die or press Space";
  if (choosingDie && !physical) q("#dice-result").append(" · Choose one die to reroll.");
  q("#physical-dice").checked = physical;
  q("#physical-dice-option").hidden = Boolean(result) && roller.inspiration_action !== "reroll";
  q("#physical-dice-form").hidden = !physical || Boolean(result && !choosingDie);
  const replacement = result && choosingDie;
  const diePicker = replacement && count === 2
    ? `<label>Die to replace <select name="die_index" required>
       <option value="">Choose a die</option>
       ${faces.map((face, index) => `<option value="${index}">Die ${index + 1} · ${face}</option>`).join("")}
       </select></label>` : "";
  q("#dice-inputs").innerHTML = diePicker + Array.from({length: replacement ? 1 : count}, (_, index) =>
    `<label>${replacement ? "New face" : `Die ${index + 1}`} <input type="number" name="face" inputmode="numeric"
        min="1" max="20" step="1" required></label>`).join("");
  const inspiration = roller.inspiration_action;
  q("#inspire-dice").hidden = !inspiration || choosingDie;
  q("#inspire-dice").textContent = inspiration === "reroll" ? "Use Inspiration: Reroll" : "Use Inspiration (Advantage)";
  q("#done-dice").hidden = !result;
  if (!open) rollerDialog.showModal();
  if (!open || !previousFocus?.isConnected || !rollerDialog.contains(previousFocus) || previousFocus.hidden || previousFocus.closest("[hidden]")) {
    (rollerDialog.querySelector(".die-body[data-die]") || (!q("#physical-dice-form").hidden && q("#dice-inputs input")) || q("#done-dice")).focus();
  }
}

function diceSound() {
  if (!q("#dice-sound").checked || !window.AudioContext) return;
  try {
    soundContext ||= new AudioContext();
    soundContext.resume().catch(() => {});
    const tone = soundContext.createOscillator(), volume = soundContext.createGain();
    const start = soundContext.currentTime;
    tone.type = "triangle";
    tone.frequency.setValueAtTime(260, start);
    tone.frequency.exponentialRampToValueAtTime(95, start + 0.15);
    volume.gain.setValueAtTime(0.13, start);
    volume.gain.exponentialRampToValueAtTime(0.001, start + 0.18);
    tone.connect(volume).connect(soundContext.destination);
    tone.start(start);
    tone.stop(start + 0.18);
  } catch { /* Audio is optional. */ }
}

async function rollerAction(action, payload = {}, animate = false) {
  if (!roller || rollerBusy) return;
  const id = roller.id, campaignId = rollerCampaign;
  const started = performance.now();
  rollerBusy = true;
  rollerDialog.setAttribute("aria-busy", "true");
  rollerDialog.querySelectorAll("button, input, select").forEach(control => control.disabled = true);
  q("#dice-error").hidden = true;
  const stage = q("#dice-stage");
  if (animate && !reducedDiceMotion.matches) {
    if (action === "inspiration") stage.children[payload.die_index ?? 0].classList.add("tumbling");
    else stage.classList.add("rolling");
  }
  if (animate) diceSound();
  let closed = false;
  try {
    const response = await write(`/api/campaigns/${campaignId}/rolls/${id}/roller/${action}`, payload);
    if (animate && !reducedDiceMotion.matches) await new Promise(resolve => setTimeout(resolve, Math.max(0, 1200 - (performance.now() - started))));
    choosingDie = false;
    roller = response.roller ?? null;
    current.roller = roller;
    closed = response.closed === true;
  } catch (error) {
    q("#dice-error").textContent = error.message;
    q("#dice-error").hidden = false;
    try { await loadCampaign(campaignId); roller = current.roller; } catch { /* Preserve the actionable error. */ }
  } finally {
    rollerBusy = false;
    rollerDialog.removeAttribute("aria-busy");
    rollerDialog.querySelectorAll("button, input, select").forEach(control => control.disabled = false);
    stage.classList.remove("rolling");
    paintRoller();
  }
  if (closed) await sendDMMessage("", id);
}

rollerDialog.addEventListener("cancel", event => event.preventDefault());
q("#dice-stage").addEventListener("click", event => {
  const die = event.target.closest("[data-die]");
  if (!die || !roller) return;
  if (roller.result) rollerAction("inspiration", {die_index: Number(die.dataset.die)}, true);
  else rollerAction("roll", {}, true);
});
rollerDialog.addEventListener("keydown", event => {
  if (event.code !== "Space" || event.repeat || physical || roller?.result || event.target.closest("input,button,select")) return;
  event.preventDefault();
  rollerAction("roll", {}, true);
});
q("#physical-dice").addEventListener("change", event => { physical = event.target.checked; paintRoller(); });
q("#physical-dice-form").addEventListener("submit", event => {
  event.preventDefault();
  const data = new FormData(event.target);
  const faces = data.getAll("face").map(Number);
  if (roller.result) rollerAction("inspiration", {die_index: Number(data.get("die_index")), face: faces[0]});
  else rollerAction("roll", {faces});
});
q("#inspire-dice").addEventListener("click", () => {
  if (roller.inspiration_action === "advantage") rollerAction("inspiration");
  else if (physical || roller.mode !== "normal") { choosingDie = true; paintRoller(); }
  else rollerAction("inspiration", {}, true);
});
q("#done-dice").addEventListener("click", () => rollerAction("continue"));
