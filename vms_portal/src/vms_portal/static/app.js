"use strict";
document.addEventListener("submit", (event) => {
  const message = event.target.dataset.confirm;
  if (message && !window.confirm(message)) event.preventDefault();
});

const selections = document.querySelectorAll('input[name="instance_id"][form="bulk-power"]');
const status = document.getElementById("selection-status");
function updateSelection() {
  if (status) status.textContent = `已選取 ${Array.from(selections).filter(item => item.checked).length} 台 VM`;
}
for (const item of selections) item.addEventListener("change", updateSelection);
for (const [id, checked] of [["select-all", true], ["select-none", false]]) {
  document.getElementById(id)?.addEventListener("click", () => {
    for (const item of selections) item.checked = checked;
    updateSelection();
  });
}
