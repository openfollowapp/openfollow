# A desktop holds the display

The error box at the top of the page means a display manager starts a desktop on this station's display at boot, so the Operator Screen can't take it over. The web UI keeps working. Setting the station to boot to the console instead frees the display; the box is gone once the station has restarted. The desktop stays installed.

In the commands, `<your-login>` is the user you created when you installed the operating system, and `<station-address>` is this station's IP address or `.local` name.

On Raspberry Pi OS, where your user has `sudo`:

```
ssh -t <your-login>@<station-address> "sudo systemctl set-default multi-user.target && sudo reboot"
```

On Debian set up with a root password, `su` asks for the **root** password:

```
ssh -t <your-login>@<station-address> "su - -c 'systemctl set-default multi-user.target && reboot'"
```

If `ssh` reports "connection refused", the station has no SSH server. Run the part inside the double quotes at a text console on the station itself.
