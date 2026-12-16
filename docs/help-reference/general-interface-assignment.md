# Network Interface Assignment

Which network each function uses, in **Advanced** network mode; in Simple the station interface carries every function and this panel is not shown. **Network Interface Settings** above answers "what address does this adapter have"; this panel answers "which adapter does each function go out on".

Useful when lighting, video, and management traffic live on separate networks – a dedicated adapter each, or tagged VLANs on one Ethernet run. Pinning keeps each protocol on its intended network: no PSN leaking onto the office LAN, no need for one flat network just because the tracker only binds one way.

## How a row is resolved

Interfaces are pinned **by name** (`eth0`, `wlan0`, `eth0.10`), not by IP address, so a pin survives a DHCP renewal or a venue change. An adapter labelled under **Network Interface Settings** reads as `Lighting (enx9c69d3ac16ab)` in every picker; one without a label shows which adapter it is, as in `enx00e04c680001 · USB 1, port 1`. The **Address** column shows the address that name currently resolves to, so you can see where a function will actually send before you save.

- **Station default** – the interface everything else falls back to. Leave it on `Auto-detect` and the system picks the primary outbound adapter.
- **Follow station default interface** – what a blank row means on the outputs, OSC input and a network video input. With Station default set to an interface the row uses it, so on a single-adapter station you never have to touch this panel. With Station default on `Auto-detect` nothing is pinned, and the Address column shows the adapter the Pi picks for each destination. A blank **Web UI** row reads `All interfaces` instead, and so does an RTP stream on `0.0.0.0`.
- A specific interface – that function uses it regardless of what Station default is.

## When a configured interface is unavailable

A function stays on the interface you gave it, always. If that interface has no address – cable out, switch port down, VLAN gone – the function **stops** and the Address column shows a red **Interface down**, or **Not connected** when the adapter itself is unplugged. It does not move to another interface.

That is deliberate. During a show, output that has stopped is something you can see and diagnose; output that quietly reappeared on the office LAN is not. It also means nothing this station sends can end up on a network you didn't choose.

The function resumes on its own as soon as the interface has an address again – no restart, no re-save. The station checks about once a second, so a cable going back in recovers within a moment. Nothing about your configuration changes while the interface is away.

From the moment its interface has no address, the on-screen display shows the function as a red row in the top-right corner, and the panel with the IP address turns red. That matters when the interface that went away is the one carrying this web page: the screen on the device is the only place left to look. The function itself is stopped after a few seconds, so the short gap an Apply or a DHCP renewal leaves shows the row without stopping anything. The video input is the exception: its picture freezes the moment the address goes, so it ends its feed at once and the **LIVE VIDEO LOST** card shows over the last picture until the camera is back.

PSN covers both directions. If PSN input cannot open its socket although the interface has an address, the on-screen display shows `PSN` as a red row with the reason while PSN output keeps sending, and the station keeps trying on its own: after two seconds, then less often, up to once a minute.

The **address** is allowed to change. If the interface is on DHCP and comes back with a different address than before, that is normal and the function follows it. Only the interface itself is fixed.

## Rows that can't be pinned

**PSN in / out** and **Discovery / marker sync** always follow Station default, sit directly under it, and are shown read-only. They carry this station's identity on the network – the address other stations and consoles see it at – so splitting them from Station default would mean the box advertised one address and answered on another.

Following Station default includes stopping with it. When the Station default interface has no address, peer discovery and marker-name sync go quiet until it returns, the same as every pinned row above – a station that kept announcing itself would put its name, version and web address on a network you did not choose. Unless you have pinned it yourself, the web UI stays reachable on every interface throughout, so the station is still there to browse to; it just stops appearing in other stations' peer lists.

## OSC input

Which interface the station takes its OSC **multicast** subscription on. Left blank it follows Station default, so on a single-adapter station there is nothing to set. It does nothing unless a multicast group is set under OSC Input, and the row says so.

Subscribing to a group is per-interface. Left to itself the system picks one, and it can pick differently from one restart to the next - so on a station with several networks, OSC sent to the group arrives after one restart and not after the next. Pinning the row is what makes it the same every time. On a station with one network there is nothing to pick and the row changes nothing.

If the pinned interface has no address, the station holds no subscription at all rather than taking one on a different network, and the Address column says so. It subscribes again on its own when the interface comes back. A listener that cannot start at all, for example because another program holds the OSC port, shows `OSC input` as a red row with the reason, whether or not the row has an interface to follow, and the station keeps trying to start it.

This row does **not** change which addresses OSC is accepted at. Ordinary OSC sent straight to the station, and OSC sent to the subnet broadcast address, arrive on every interface whatever this row is set to - that is how the listener has to be bound for multicast to work at all. To restrict who may send, use **Allowed sender IPs** under OSC Input.

## RTTrPM and OSC outputs

**RTTrPM output**, and one **OSC Destination** row per destination, choose the interface those messages leave from. Left blank they follow Station default, like OTP. With Station default on `Auto-detect` too, nothing is pinned: the Pi picks the adapter for each destination from its address, and the Address column shows the adapter and address it picks right now.

A pinned row sends only on that interface. A destination the interface cannot reach gets nothing rather than being sent over another adapter. Multicast and broadcast destinations go out on the pinned interface, and TCP destinations connect and reconnect over it.

A destination on this station itself (`127.0.0.1` or `localhost`) never leaves the box, so it is never pinned and its Address column reads `Loopback`. An OSC destination at one of this station's own network addresses never leaves it either: it is delivered on the station whatever its row is set to, and its Address column reads `This station`.

If the pinned interface has no address, those messages stop. An OSC Output row's Diagnostics and a zone's test send say `interface eth1 is down`, and the on-screen display shows `OSC output` or `RTTrPM output` as a red row in the top-right corner. They resume when the interface comes back. A zone crossing that happened while its interface was down is not sent late.

These pins belong to this station. A config export leaves them out, and an import keeps the pins this station already has for destinations it already has; a destination new to it follows Station default.

## Video input

The interface the camera is reached through, named after the active video source. Left blank it follows Station default, like the outputs. With Station default on `Auto-detect` too, nothing is pinned: the Pi picks the adapter that reaches the camera, and the Address column shows the one it picks right now, or `All interfaces` for an RTP stream every adapter receives.

- **SRT** connects only through the pinned interface. On macOS the station checks instead that the routing table already reaches the camera there.
- **RTSP** cannot be bound to an interface, so before each connection the station checks which interface the routing table would use for the camera, and does not connect when it is another one. Multicast streams are joined on the pinned interface.
- **RTP** receives only on the pinned interface: a multicast group is joined there, and a unicast stream is accepted only at its address. An RTP URL naming another interface's address is refused. Left blank, only a multicast group follows Station default: an RTP URL on `0.0.0.0` receives on every interface, so blank reads `All interfaces` for it, and one naming an address receives at that address.

A camera the pin refuses shows why on every video surface: `Interface down` when the pinned interface has no address, `Wrong interface` when the camera is reached through another one. The station keeps retrying and the video returns on its own. A camera served by this station itself is never refused, and its Address reads `This station`. It stops only when the interface holding its own address goes down, and comes back with it.

NDI® chooses its own interface, and the Pi Camera, USB cameras and the Media Gallery are not network inputs, so for them the row is read-only. A saved pin is kept for when a network source is chosen again, and like the other pins it is left out of a config export.

## Web UI

This page. Left blank it answers on every interface, which is what you want on almost every station – it is how you reach the box, not something the show depends on.

Pin it when management traffic has to stay off a show network: with the row set to one interface, the web UI answers only at that interface's address and is simply not there on the others.

This is the one row that does **not** stop when its interface goes away. It falls back to answering everywhere and says so both at the top of this panel and on the station's own screen, which lists the addresses that really reach it rather than the ones the pin asked for. Every other function going quiet is something you can diagnose from another station; a config page that went quiet would leave nobody able to undo the setting that did it.

Two things stay true whichever way this row is set. The screen on the station always reaches the UI, so the built-in browser keeps working. And the station's own **Network** screen, reached with the Settings key, can put the UI back on every interface without a working web page – it lists the addresses that reach the station and offers **Serve web UI on all interfaces**. That is the way back if you pin this row to the wrong interface.

Changing this row takes effect on restart: the web UI cannot move the socket it is answering your request on. Once you **Save** it, the panel offers a red **Restart OpenFollow** while the saved pin and the running one differ, and tells you the address to use afterwards. Restarting is its own step and saves nothing. It asks first, because every output pauses until OpenFollow is back, and it is refused while a software update is running.

For the same reason this row is the one exception to *the address is allowed to change*, above. The data planes re-resolve their interface and follow a new lease on their own; the web UI holds the address it opened with until the next restart. If the pinned interface is on DHCP and its address moves, the UI keeps answering at the old one until you restart the station. The station's own **Network** screen says so in as many words, listing the addresses that really reach it and naming the bind that no longer does.

If that matters for a venue, give the interface a static address, or leave this row blank so the UI answers everywhere.

Note that this row moves the web UI only. `Station default` still decides the address this station is *known* by – what appears in other stations' peer lists and in PSN.

## USB Ethernet adapters

A USB Ethernet adapter is named after its own hardware address, so it appears as something like `enx88a29edf04e3` rather than `eth1`. The name is long, but it belongs to that one physical adapter and stays the same wherever it is plugged in and whatever else is fitted. An adapter without a hardware address of its own keeps an `ethN` name in the order adapters are found.

That matters because a plain `eth1` is handed out in the order adapters are found at boot, not by which adapter it is. With two fitted, `eth1` and `eth2` can trade places after a restart, and since a pin stores the name, the function would carry on sending to a name that now means the other adapter. Nothing looks wrong in that state, which is why the naming is worth the ugliness.

Replacing a failed adapter gives you a new name, so re-pick the affected rows. A row pinned to an adapter that is no longer present stops and shows **Not connected** rather than moving to another one. A label tells long names apart: give each adapter one under **Network Interface Settings**.

A newly plugged adapter keeps whatever name it already had until it is unplugged and back in, or the station restarts.

## Saving

Save applies immediately to the running station. PSN, OTP, and the other data planes rebind their sockets in place – no restart, and no interruption to anything on an interface you didn't change. Changing **Video input** reconnects the video source. The **Web UI** row is the exception and waits for a restart, as described above.

The Address column and the dropdowns keep themselves current: an adapter plugged in or out, a new VLAN, a changed address or a new label shows within a few seconds, and a choice you have not saved yet stays selected. **Scan** re-reads all of it at once.
