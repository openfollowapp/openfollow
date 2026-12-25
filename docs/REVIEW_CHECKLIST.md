# Failure classes to look for in a large review

A line-by-line review misses these: each line is right on its own, and the fault
only shows in the timing, on a slow card, on another machine, or in the place next
door. A review of the whole codebase, or of a large change, goes through the list
on purpose, class by class, besides its usual reading.

For each class: what goes wrong, then where to look. Every class here has occurred
at least twice, or can obviously come back. A new class is added in the change that
fixes its first case. The entry describes the class, never the report.

## Waiting on the frame loop

Everything called from `_animate`, a housekeeping check, a GTK callback or an
on-screen menu runs on one thread. While it waits, no marker moves and the outputs
withhold the markers.

- **Disk.** `fsync`, a rename, a directory scan, closing a recording: each can take
  half a minute on a busy or slow card. So can `find_spec` and a first `import`, which
  list the folder the config is saved in. Look for: `fsync`, `save_`, `open(`,
  `find_spec`, `.stop()`, `.join(` reached from the frame loop.
- **A lock another thread holds while it waits.** Look for: what every `with <lock>`
  block does inside, and whether the frame loop ever takes the same lock.
- **Name lookups, connections and programs.** Look for: any host name handled outside
  a worker thread, `subprocess.run` without a timeout, `sudo` with a dead DNS server,
  a harmless-looking getter that runs a program.
- **Work that left the loop and still stops it.** A native call holds the interpreter
  lock, a shared thread pool is used up by one slow job, a thread blocked in a socket
  read is joined. Look for: building model sessions, SDL and pygame start-up, closing
  a socket and then joining its thread. Measure the age of the last frame.

## Success that is none

- **A failure is taken for success.** A step logs its error and returns normally, an
  exit code 0 is taken for the effect, a page does not look at the answer. Look for:
  `except ...: log; return` in `start()` and `open()`, results nobody uses,
  `|| true` before a "done" marker, `fetch` without `response.ok`.
- **Recorded before it happened.** The new value is stored as current, then applied;
  when that fails, nothing tries again. Look for: where a cache, an mtime or the
  running config is advanced, relative to the action.
- **"Could not be read" becomes "none", "off" or "OK".** Look for: `or ""`,
  `except ...: return []`, a timeout that reads as empty. Ask what the empty value
  means to every reader. Unknown needs a value of its own, up to the screen.
- **The call succeeds and nothing arrives.** The system accepts a bind, a group join
  or a send that can never work. Look for: the station's own address, loopback, the
  wildcard, IPv6 first, a port that someone already holds. Check at the receiver.
- **A stand-in looks healthy.** A placeholder, a last value or an old message is
  shown or sent as live. Look for: what exactly sets "connected" and "running", and
  whether a placeholder or a repeated event can set it.

## A thread or service that ends, or never starts

- **One bad input ends the loop for good.** Look for: receive and send loops whose
  `try` stands outside the `while`, and one `try` around a loop over all markers or
  devices.
- **The wrong exception is caught.** Libraries raise what nobody expects: a
  `ValueError` for a host name, a `SystemError` on unplugging, a `UnicodeDecodeError`
  for a device name. Look for: `except OSError` around calls into a library or a tool.
- **Absent at the start means absent for good.** Look for: an early `return` in
  `start()` or `init_*`, an address resolved once and kept, a retry limit.
- **What never started is not missed.** Status and retry loops go over the running
  services instead of the configured ones, so the fault does not even show.
- **Nothing triggers the recovery.** A source falls silent without an error. Look for:
  what starts a reconnect when no error comes. Pull the cable instead of stopping the
  sender.
- **A side job hangs on a path that can stop.** Expiry, retries and saves that are
  called from an input, draw or receive path. Ask what still runs with a menu open,
  no peer, no video, no screen, and what each early `return` skips.
- **A loop without a pause.** Look for: `continue` on a path that did not wait.

## Late, twice or out of order

- **A result lands after its state has moved on.** Look for: work handed to a thread,
  `idle_add`, page polls. Is the generation taken before the work and compared at the
  delivery, under the lock?
- **A stop reaches the next generation, or an old worker outlives it.** Look for: a
  stop event that is cleared instead of made anew, a worker that writes after `stop`.
- **A deadlock on closing.** Look for: `join`, `close` and `stop` inside a lock that
  the thread's own callback takes.
- **Values that belong together are read apart.** Look for: two reads of a shared
  field in one function, a check under a lock with the action after it.
- **An old value that is applied late.** A position queued while a menu was open, a
  deflected puck at the unlock. Look for: what a queue, a latch or a grab holds when
  its consumer pauses.
- **A busy flag without a way out.** Look for: what clears `pending` or an open
  dialog when the worker raises, cannot start, or never answers.
- **A verdict that outlives its cause.** A cached failure, a retry count, a status
  row. Look for: which event clears it, on every way out.

## State that is written twice

- **The running config, the file and the browser disagree.** Look for: every
  read-modify-write, and whether its base is the file as it is now.
- **An index or a name in place of an identity.** A row deleted elsewhere makes the
  edit hit its neighbour, two adapters swap names, two devices of one kind share a
  status. Look for: positions in routes, maps keyed by `ethN`, display name, address
  or path, and `[0]` or "the first that is up". Try two of everything.
- **Saving one thing saves the whole form,** or drops what was not sent. Look for:
  what a route does with a field that the request leaves out.
- **A list that cannot show the saved value.** The browser shows its first entry, and
  the next save stores that. Look for: every `<select>` whose options come from a scan
  or are fewer than the config accepts.
- **A page that refreshes under the hand.** Look for: every poll whose target holds an
  input, a button or a scroll position.
- **A file that cannot be read is replaced.** Look for: defaults written where a read
  failed.

## One place changed, its twin did not

- **A rule holds on one way in and not on the others.** A value arrives by form, API,
  push, import, restore, OSC, on-screen menu, hand edit, first start and reset. Look
  for: each way in, and whether it normalises, saves, applies and announces alike.
  Compare the start with the live change and the reconnect.
- **A list that is kept twice.** Fields, kinds, modes, limits. Look for: "mirrors",
  "keep in sync", every list of config fields, every list of on-screen modes, HTML
  limits against the config class.
- **What belongs to one station travels to another.** An interface, a path, a PIN, a
  port. Look for: every new field that names something on this machine, in export,
  push, import, reset and the example config.
- **A missing key gets a meaning.** Look for: each new field against a file of the
  last release, an import without it, and a broken value. "Keep what the station has"
  is not "default".

## Values

- **Feet where metres belong.** Look for: every way a form value leaves the page, and
  the unit it was drawn in.
- **A frame of reference applied on one path only.** Picture orientation, axis
  mapping, Z offset. Look for: every reader of a value when one of them converts it.
- **It passes the check and is not usable.** NaN, infinity, `True` as a number, a
  superscript digit, a number with a thousand digits, a float too large for the wire.
  Look for: clamps without `isfinite`, `isdigit()` before `int()`, `bool("false")`.
- **Speed and thresholds per frame.** Samples come slower than the frames, or a
  decision feeds on its own result and flips. Look for: every division by the frame
  time, every threshold without a hold time, the sign of every hysteresis.
- **The clock goes backwards.** Stations without a battery start in the past. Look
  for: `<` or `>` on wall-clock times where "different" is meant, durations that are
  not on the monotonic clock, sorting or pruning by time.

## Growth

- **Fine with three, broken with thirty.** Look for: one datagram per frame, a parse,
  a program or a projection per item or request. Try 40 markers and 80 zones.
- **A lasting state handled as an event.** Look for: a log line per frame, poll or
  packet, and a handler that saves the same value again when a console resends it.
- **Set up on every rebuild, never taken down.** Look for: `connect(`, `add_probe`,
  `Thread(`, a session, inside something that runs again. Let a dead source reconnect
  for an hour and count the open files.
- **A table that grows with what the network sends.** Look for: a map keyed by a
  sender, an id or a session, without a cap or an expiry that runs by itself.

## Input

- **An edge that is lost or kept.** A key held while a menu closes acts twice or
  sticks, the first reading of a new device counts as movement. Look for: tables of
  previous states, edges read behind `or` or an early `return`, a release that never
  comes.
- **A mode that one device cannot leave, or that an input passes by.** Look for: every
  input route against every on-screen mode. Leave it with the gamepad only, and with
  an empty list.

## The environment

- **Import order changes behaviour.** Look for: `os.environ`, `setdefault`, and what a
  package does when it is imported.
- **A default that differs elsewhere.** Look for: unset properties of GStreamer
  elements (pixel aspect, stream format, retries, queue limits), multicast options,
  relative paths, the interface left to the system.
- **The output of a system tool is taken as fixed.** It changes with language, version
  and platform. Look for: every parser of a program's output, and `LC_ALL=C`.
- **Only one hardware state was tried.** No screen, a second screen, no network, no
  device, everything plugged in later. Look for: what is skipped along with a missing
  screen or device.
- **A first start is not a second start.** No caches, no plugin registry, every unit
  reading at once.

## Packages and updates

- **An upgrade that is cut short.** Look for: units stopped or disabled before the
  step that can fail, and a job that stops the service it runs in.
- **A limit that hits every child process.** Look for: environment and sandbox lines
  in the units, against `sudo`, the display session and the updater.
- **The way back to the last release.** Look for: a renamed or reused config key that
  the older version reads differently.
- **A dependency that this machine happens to have,** or that a station without
  internet cannot fetch.

## Leaks

- **A login in a URL.** In the path, the query and the user part, with an unencoded
  `@`. Look for: every log line, page, export and bundle that shows a stream address.
- **Files that nobody removes.** Uploads that failed, temporary files, test data.

## Tests that cannot find it

- **The fake behaves as the code assumes.** Code and test share the mistake, so
  everything is green. Look for: a stub that ignores its arguments, answers at once,
  or returns what the real library never returns. Does anything run the real one?
- **Round trips.** `inverse(f(x)) == x` holds for a wrong `f` too. Look for: one value
  known from outside for every axis, sign and unit.
- **A fix that a merge takes back,** along with its test. Look for: deleted tests and
  routes in long-lived changes, compared with `main` as it is now.

## When a finding is confirmed

Look for its siblings before fixing it: the same call elsewhere, the other
platform's branch, the other protocol, the other form. Then reproduce it under the
condition that makes it visible, since on a fast disk with every device attached
most of these pass:

- a slow USB stick, or a disk kept busy by a second writer
- no screen, no network, a DNS server that does not answer
- the clock set back
- two browsers on the same page, two devices of one kind
- a console that resends the same value 30 times a second
- a second station that sends at the same time

A gap that a change accepts and names becomes an issue, or it is found again.
