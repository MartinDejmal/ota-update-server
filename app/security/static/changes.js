"use strict";

const changeForm = document.getElementById("change-decision");
changeForm?.addEventListener("submit", async event => {
  event.preventDefault();
  const action = event.submitter?.value;
  if (action !== "approve" && action !== "reject") return;
  const reason = changeForm.elements.reason.value.trim();
  if (action === "reject" && !reason) {
    notify("Vyplňte důvod zamítnutí.", true);
    return;
  }
  await run(changeForm, async () => {
    try {
      await api("/changes/" + changeForm.dataset.changeId + "/" + action, {
        method: "POST", body: {reason: reason || null}
      });
      window.location.reload();
    } catch (error) {
      if (error.status === 409) {
        window.location.reload();
        return;
      }
      if (error.status === 503 || error.status === 429) {
        notify("Server je dočasně nedostupný. Před opakováním zkontrolujte stav návrhu.", true);
        return;
      }
      throw error;
    }
  });
});

// A click before this deferred script loads would submit the form as a GET.
changeForm?.querySelectorAll('button[type="submit"]').forEach(button => button.disabled = false);
