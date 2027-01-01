// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 OpenFollow Project
// Copyright (C) 2026 Paul Hermann and Michel Honold

// Says when what the page shows is no longer renewed.
function lost(isLost) {
  document.getElementById("lost").hidden = !isLost;
}
for (const event of ["htmx:sendError", "htmx:responseError", "htmx:timeout"]) {
  document.addEventListener(event, () => lost(true));
}
document.addEventListener("htmx:afterSwap", () => lost(false));

// Nobody looks: then the service need not look at the devices either.
document.addEventListener("htmx:beforeRequest", (event) => {
  if (document.hidden) event.preventDefault();
});
