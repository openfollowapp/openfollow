# The Operator Screen could not start normally

::: linux
OpenFollow needs a graphics device with a working driver to show the Operator Screen. When it cannot use one, it starts in a reduced way, so the web UI still answers. The box at the top of the page says which way.

- **Operator Screen without 3D acceleration** (orange) – the processor draws the picture. It can stutter, and the station has less power left for video and person detection. Do not use it in a show.
- **No display** (red) – there is no Operator Screen at all. Markers, outputs and inputs that need no screen keep running.

The usual causes:

- **A virtual machine** – its virtual graphics card has no 3D acceleration, or it has no graphics card. Turn on 3D acceleration in the virtual machine's display settings.
- **An NVIDIA card with NVIDIA's own driver** – the driver has to be loaded with `nvidia-drm.modeset=1`.
- **A desktop** – it starts at boot and holds the display. The station then shows a second box about it, with the steps.
- **A PC without a graphics driver** – many AMD and some Intel graphics need Debian's `firmware-amd-graphics` or `firmware-intel-graphics` package.

OpenFollow tries the normal way again each time it restarts, so the box is gone once the cause is fixed and the station has restarted. A display plugged in later does not bring the Operator Screen back by itself.

What went wrong is in section E11 of the diagnostics file, under Status & Diagnostics.
:::

::: macos
This box appears only on a Linux station.
:::
