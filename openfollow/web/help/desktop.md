# A desktop starts at boot

::: linux
The error box at the top of the page means a display manager starts a desktop on this station's display at boot, which can keep the Operator Screen off it. The web UI keeps working. Setting the station to boot to the console instead frees the display; the box is gone once the station has restarted. The desktop stays installed.

In the commands, `<your-login>` is the user you created when you installed the operating system, and `<station-address>` is this station's IP address or `.local` name.

Where your user has `sudo`, as on Raspberry Pi OS:

```
ssh -t <your-login>@<station-address> "sudo systemctl set-default multi-user.target && sudo reboot"
```

On Debian set up with a root password, `su` asks for the **root** password:

```
ssh -t <your-login>@<station-address> "su - -c 'systemctl set-default multi-user.target && reboot'"
```

If `ssh` reports "connection refused", the station has no SSH server. Run the part inside the double quotes at a text console on the station itself.
:::

::: macos
This box appears only on a Linux station.
:::
