# Failure classes to look for in a large review

A line-by-line review misses these: each line is right on its own, and the fault
only shows in the timing, on a slow card, or in the place next door. A review of
the whole codebase, or of a large change, goes through the list on purpose, class
by class, besides its usual reading.

For each class: what goes wrong, then where to look. A new class is added in the
change that fixes its first case. The entry describes the class, never the report.

## Waiting on the frame loop

Everything called from `_animate`, a housekeeping check, a GTK callback or an
on-screen menu runs on one thread. While it waits, no marker moves and the outputs
withhold the markers.

- **Disk.** `fsync`, a rename, a directory scan, closing a recording: each can take
  half a minute on a busy or slow card. Look for: `fsync`, `save_`, `open(`,
  `.stop()`, `.join(` reached from the frame loop.
- **A lock another thread holds while it waits.** The frame loop then waits just as
  long. Look for: what every `with <lock>` block does inside, and whether the frame
  loop ever takes the same lock.
- **Name lookups and connections.** `getaddrinfo`, a TCP connect, `sudo` with a dead
  DNS server. Look for: any host name or URL handled outside a worker thread.
- **External programs.** `subprocess.run` without a timeout, or with one longer than
  a frame.

## A thread that ends or never starts

- **One bad input ends the loop for good.** A malformed datagram, an id or a float
  that the wire format cannot hold. Look for: receive and send loops whose `try`
  stands outside the `while`.
- **A start that gives up once.** The first attempt fails or is refused, and nothing
  tries again. Look for: an early `return` in `start()` and in a build step.
- **A loop without a pause.** A source that delivers nothing makes it spin at full
  load. Look for: `continue` on a path that did not wait.
- **A stop that reaches the next generation.** Look for: a stop event that is cleared
  instead of made anew.

## State that is written twice

- **The running config, the file and the browser disagree.** A page edits what was
  drawn minutes ago, a reload brings back what a save has not written yet. Look for:
  every read-modify-write, and whether its base is the file as it is now.
- **An index in place of an identity.** A row deleted elsewhere makes the edit hit its
  neighbour. Look for: routes and handlers that address a list entry by position.
- **Saving one thing saves the whole form,** or drops what was not sent. Look for:
  what a route does with a field that the request leaves out.
- **A file that cannot be read is replaced.** Look for: defaults written where a read
  failed.

## Units and frames of reference

- **Feet where metres belong.** Look for: every way a form value leaves the page,
  the broadcast, the preview and the wizard included, and the unit it was drawn in.
- **A value adjusted on one path only.** Picture orientation, camera roll, axis
  mapping, Z offset. Look for: every reader of the value when one of them converts it.
- **Hysteresis with the wrong sign.** A marker at rest on an edge must not switch.

## Time

- **The clock goes backwards.** Stations without a battery start in the past. Look
  for: a wall-clock or mtime comparison with `<` or `>` where "different" is meant,
  and durations that are not measured on the monotonic clock.
- **An old value that is applied late.** A position queued while a menu was open, a
  deflected puck at the unlock, a held key after a mode change. Look for: what a
  queue, a latch or a grab holds when its consumer pauses.
- **A device that is back before its loss was noticed.** Look for: polling that
  compares names only.

## Libraries and the environment

- **Import order changes behaviour.** A library sets an environment variable or picks
  a driver when it is loaded, and the next one finds it set. Look for:
  `os.environ`, `setdefault`, and what an imported package does at import time.
- **Only one hardware state was tried.** No screen, a second screen, no network, no
  device, everything plugged in later. Look for: code that runs only after a screen
  or a device was found, and what is skipped along with it.
- **A first start is not a second start.** No caches, no plugin registry, a file
  system that is still growing, every unit reading at once. Look for: work that is
  done once per system.

## Packages and updates

- **An upgrade that is cut short.** Look for: units that are stopped or disabled
  before the step that can fail.
- **The way back to the last release.** Look for: a renamed or reused config key that
  the older version reads differently.
- **A dependency that this machine happens to have.** Look for: libraries, plugins
  and tools that no package pulls in.

## Leaks

- **A login in a URL.** In the path, the query and the user part. Look for: every
  log line, page, export and bundle that shows a stream address.
- **Files that nobody removes.** Uploads that failed, temporary files, test data.

## When a finding is confirmed

Look for its siblings before fixing it: the same call elsewhere, the other
platform's branch, the other protocol, the other form. Then reproduce it under the
condition that makes it visible, since on a fast disk with every device attached
most of these pass:

- a slow USB stick, or a disk kept busy by a second writer
- no screen, no network, a DNS server that does not answer
- the clock set back
- two browsers on the same page
- a second station that sends at the same time
