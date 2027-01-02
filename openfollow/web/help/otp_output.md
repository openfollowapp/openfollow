# OTP Output

Sends marker positions as ANSI E1.59 Object Transform Protocol (OTP) multicast, alongside any other output. Marker ID 1 appears as OTP point 1, and so on. Shown while **OTP output** is on under Features (General tab).

## OTP Network

- **OTP output** – master toggle. Off by default.
- **System Number** – OTP system, 1–200. It sets the multicast addresses. Default `1`.
- **Multicast addresses** – read-only: **Transform** carries positions (`239.159.1.1` for System Number 1), **Advertisement** carries discovery (`239.159.2.1`): every 10 s the system number and the marker names, which a receiver also gets within 5 s when it asks for them.
- **UDP Port** – 1–65535. Default `5568`.
- **Priority** – 0–200. Receivers prefer the source with the higher value. Default `100`.
- **Source Interface** – read-only: the interface OTP leaves from, set under **General → Network Interface Assignment**. Not shown in Simple network mode. A pinned interface that is down stops OTP until it returns.

**Save** applies live.

## Axes (Advanced)

- **Up Axis** – which axis carries height. **Z up (default)** sends the stage frame unchanged: X stage left, Y upstage, Z up.
- **Axis Swap**, **Axis Flip** – then change the order and direction of the axes.
- **Sent As** – read-only: the stage direction each OTP axis carries.

A receiver's own remap adds to this one.
