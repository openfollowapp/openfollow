# A desktop holds the display

The error box at the top of the page means a display manager starts a desktop on this station's display, so the Operator Screen can't take it over. The web UI keeps working. Turning the display manager off frees the display; the box is gone once the station has restarted.

In the command, `<your-login>` is the user you created when you installed the operating system, `<station-address>` is this station's IP address or `.local` name, and `<unit>` is the display manager's service: `gdm3` for GDM, `lightdm` for LightDM, `sddm` for SDDM, otherwise the name the box shows.

```
ssh -t <your-login>@<station-address> "sudo systemctl disable <unit> && sudo reboot"
```

`sudo` asks for your own password. Without `sudo`, the System permissions box shows as well; its `?` covers that first.
