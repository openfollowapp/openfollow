// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 OpenFollow Project
// Copyright (C) 2026 Paul Hermann and Michel Honold

// Says when what the page shows is no longer renewed.
function lost(isLost) {
  const note = document.getElementById("lost");
  if (note) note.hidden = !isLost;
}
for (const event of ["htmx:sendError", "htmx:responseError", "htmx:timeout"]) {
  document.addEventListener(event, () => lost(true));
}
document.addEventListener("htmx:afterSwap", () => lost(false));

// Nobody looks: then the service need not look at the devices either.
document.addEventListener("htmx:beforeRequest", (event) => {
  if (document.hidden && event.target.id === "state") event.preventDefault();
});

// What HDMI shows during a run. A new picture replaces the old one only once it is there.
function lookAtScreen() {
  if (document.hidden || !document.getElementById("screen")) return;
  const picture = new Image();
  picture.alt = "";
  picture.onload = () => document.getElementById("screen")?.replaceChildren(picture);
  picture.onerror = () => document.getElementById("screen")?.replaceChildren(); // an old one is not what it shows now
  picture.src = `/screen?${Date.now()}`;
}
lookAtScreen();
setInterval(lookAtScreen, 3000);
document.addEventListener("htmx:oobAfterSwap", (event) => {
  if (event.detail.target.querySelector("#screen")) lookAtScreen(); // the answer to a button brings an empty one
});
