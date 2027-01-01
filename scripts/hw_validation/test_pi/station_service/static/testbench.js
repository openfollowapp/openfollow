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
  if (document.hidden && ["state", "hand"].includes(event.target.id)) event.preventDefault();
});

// What is renewed by itself would take a button away between pressing and letting go of it, and the click with it.
let pressing = false;
document.addEventListener("pointerdown", () => { pressing = true; });
for (const name of ["pointerup", "pointercancel", "contextmenu"]) { // a menu may keep the pointerup for itself
  document.addEventListener(name, () => setTimeout(() => { pressing = false; }, 50));
}
document.addEventListener("htmx:beforeSwap", (event) => {
  const { requestConfig, isError } = event.detail;
  if (pressing && ["state", "hand"].includes(requestConfig.elt.id)) event.detail.shouldSwap = false;
  if (isError) lost(true); // a button that was renewed meanwhile cannot say it itself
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

// The page By hand: one picture after the other, each asked for once the last one is there.
let watching = false;
async function watchHdmi() {
  const canvas = document.getElementById("hdmi");
  const none = document.getElementById("hdmi-none");
  if (!canvas || watching) return;
  watching = true;
  let number = 0;
  while (!document.hidden) {
    let why = "The test Pi does not answer.";
    let picture = null;
    try {
      const answer = await fetch(`/hand/hdmi?after=${number}`);
      const next = answer.headers.get("X-Picture");
      if (next) {
        picture = await createImageBitmap(await answer.blob());
        number = next;
      } else {
        why = answer.redirected ? "Sign in again to see the picture." : (await answer.text()) || "There is no picture yet.";
      }
    } catch {
      picture = null;
    }
    canvas.hidden = !picture;
    none.hidden = Boolean(picture);
    if (picture) {
      canvas.getContext("2d").drawImage(picture, 0, 0, canvas.width, canvas.height);
      picture.close();
    } else {
      none.textContent = why;
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }
  watching = false;
}
watchHdmi();
document.addEventListener("visibilitychange", watchHdmi);
