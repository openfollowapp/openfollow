% # MIDI page partial. Rendered inside the
% # Input tab. Two sub-sections,
% # each its own form so saves are independent: Devices, Virtual
% # Faders.
% #
% # Provider data threaded from the route handler:
% # - ``discovered_devices``: list[dict] of currently-connected MIDI
% # ports (identifier / port_name / product / serial /
% # usb_socket / usb_label).
% # - ``bound_devices``: per patch id, the identifier of the device
% # its Device dropdown selects (the one ``apply_config`` opens).
% # - ``valid_fader_midi_types``: the configuration's tuple constant
% # used to populate the fader source-type dropdown.
<div id="midi-section" class="section {{'saved' if defined('saved') and saved else ''}}" data-fold-key="midi" data-help="midi">
 <div class="section-head">
 <h2>MIDI</h2>
 </div>

 % # ----------------------------------------------------------------
 % # MIDI Patches: Each patch is a
 % # stable, integer-ID'd slot the operator assigns a connected
 % # device to. The patch *id* is the foreign key the rest of the
 % # system (fader sources, OSC binding triggers) references – not
 % # the port name or the optional alias. "Add new
 % # MIDI Patch" appends a row; each row saves / deletes
 % # independently. The substrate's ``apply_config`` opens / closes
 % # the listener port for each patch on the next hot-reload tick.
 % #
 % # ``discovered_devices`` is the list of currently-connected ports
 % # (identifier / port_name / product / serial /
 % # usb_socket / usb_label). A patch whose
 % # bound device is unplugged keeps its binding (shown as "(not
 % # connected)") and re-submitting the row preserves it.
 % # ----------------------------------------------------------------
 <div class="group" data-feature="midi">
 <h3 class="group-title">MIDI Patches</h3>
 % if config.midi.patches:
 <div class="row">
 <table class="data-table">
 <thead>
 <tr>
 <th style="width:3rem">ID</th>
 <th>Alias</th>
 <th>Device</th>
 <th></th>
 </tr>
 </thead>
 <tbody>
 % # ``connected_ids`` lets us tell whether a patch's
 % # bound device is currently plugged in, so a
 % # disconnected binding can be shown (and preserved)
 % # rather than silently dropped on the next save.
 % connected_ids = set(d['identifier'] for d in discovered_devices)
 % for patch in config.midi.patches:
 % bound = bound_devices.get(patch.id, patch.identifier)
 <tr>
 <td><span class="patch-id">{{patch.id}}</span></td>
 <td>
 <input type="text" form="patch-{{patch.id}}-form" name="alias" value="{{patch.alias}}" placeholder="(optional)" maxlength="64">
 </td>
 <td>
 <select form="patch-{{patch.id}}-form" name="device">
 <option value="" {{'selected' if not bound else ''}}>– none –</option>
 % for device in discovered_devices:
 % unit = device['serial'] or device.get('usb_label')
 <option value="{{device['identifier']}}" {{'selected' if device['identifier'] == bound else ''}}>{{device['port_name']}}{{' – ' + unit if unit else ''}}</option>
 % end
 % # Disconnected binding: the device this patch
 % # points at isn't currently connected. Offer a
 % # selected option carrying the patch's own
 % # identifier so a save round-trips the binding.
 % if bound and bound not in connected_ids:
 <option value="{{patch.identifier}}" selected>{{patch.port_name or patch.identifier}} (not connected)</option>
 % end
 </select>
 </td>
 <td class="row-actions">
 <button type="submit" form="patch-{{patch.id}}-form" class="save-btn small">Save</button>
 <button type="button" class="danger small"
 hx-post="/section/midi/patches/{{patch.id}}/delete"
 hx-target="#midi-section"
 hx-swap="outerHTML"
 hx-confirm="Delete patch {{patch.id}}{{' (' + patch.alias + ')' if patch.alias else ''}}?"
 data-confirm-title="Delete patch?" data-confirm-label="Delete" data-confirm-danger>Delete</button>
 </td>
 </tr>
 % end
 </tbody>
 </table>
 % # Per-row form elements live outside the table (HTML5
 % # ``form="id"`` association keeps markup valid (browser
 % # reparents <form> straddling <td> and silently breaks Save).
 % for patch in config.midi.patches:
 <form id="patch-{{patch.id}}-form"
 hx-post="/section/midi/patches/{{patch.id}}"
 hx-target="#midi-section"
 hx-swap="outerHTML"></form>
 % end
 </div>
 % else:
 <div class="row">
 <p class="field-note-msg">No MIDI patches yet. Add one, give it an alias, and assign a connected device.</p>
 </div>
 % end
 <div class="actions">
 <button type="button" class="save-btn"
 hx-post="/section/midi/patches/add"
 hx-target="#midi-section"
 hx-swap="outerHTML">Add new MIDI Patch</button>
 </div>
 </div>

 % # ----------------------------------------------------------------
 % # Virtual Faders – visual mixer-style strip row + detail panel.
 % # Each strip is a vertical fader graphic the operator can click
 % # to load that fader's editable config into the detail panel
 % # below. The strips render the live values; while "Show live"
 % # runs, HTMX out-of-band swaps refresh them: the strip's fill bar + handle + numeric
 % # value are id-keyed so the poll response targets each one
 % # without re-rendering the click handler / selection state.
 % # ----------------------------------------------------------------
 <div class="group">
 <h3 class="group-title">Virtual Faders</h3>
 <button type="button" class="secondary small" data-midi-live aria-pressed="false" onclick="midiToggleLive()">Show live</button>
 % # ``selected_fader`` ships from the route handler – defaults
 % # to 1 on initial render, but a save handler can pass the
 % # just-saved fader's index so re-rendering after a per-fader
 % # save doesn't snap selection back to fader 1. The
 % # ``defined()`` guard keeps the ``index.tpl`` include
 % # working without having to thread the kwarg through every
 % # caller – only the per-fader save path overrides the default.
 % selected_fader = selected_fader if defined('selected_fader') else 1
 % # ARIA: the strips were originally marked up as ``role="tab"``
 % # / ``role="tablist"`` but the related ``role="tabpanel"`` /
 % # Treated as plain toggle buttons with aria-pressed (more accurate
 % # than tabs): buttons swap one shared content panel.
 <div class="midi-fader-strips" role="group" aria-label="Virtual faders">
 % live_faders = {entry['index']: entry for entry in (fader_values if defined('fader_values') else [])}
 % for idx, fader in enumerate(config.virtual_faders.faders, start=1):
 % # Selection indicator: ``selected_fader`` controls
 % # which strip starts selected. The browser-side
 % # click handler toggles ``data-selected``; HTMX
 % # swaps the detail panel via the ``hx-get`` below.
 % live = live_faders.get(idx)
 % value = live['value'] if live else fader.default_value
 % fill_pct = '%g' % (max(0.0, min(1.0, value)) * 100)
 % display_name = fader.name or 'Fader %d' % idx
 % is_selected = (idx == selected_fader)
 % # Tint the strip with the fader's assigned colour. Driven
 % # via a CSS var (not inline background) so the higher-
 % # specificity hover / [data-selected] rules still win. The
 % # black default reads as "no colour chosen", so emit
 % # ``transparent`` for it – an unconfigured strip keeps its
 % # prior untinted look instead of a 25%-black wash.
 % _fader_color = getattr(fader, 'color', None) or '#000000'
 % fader_tint = (_fader_color + '40') if _fader_color != '#000000' else 'transparent'
 <button type="button" class="midi-fader-strip"
 style="--fader-tint:{{fader_tint}}"
 aria-pressed="{{'true' if is_selected else 'false'}}"
 aria-label="{{display_name}}"
 data-fader-idx="{{idx}}"
 data-selected="{{'true' if is_selected else 'false'}}"
 hx-get="/section/midi/faders/{{idx}}/detail"
 hx-target="#midi-fader-detail-panel"
 hx-swap="innerHTML"
 onclick="document.querySelectorAll('.midi-fader-strip').forEach(function(s){s.dataset.selected = (s === this) ? 'true' : 'false'; s.setAttribute('aria-pressed', s === this ? 'true' : 'false');}.bind(this));">
 <span class="midi-fader-strip-num">{{idx}}</span>
 <div class="midi-fader-strip-track">
 <div id="midi-fader-strip-fill-{{idx}}"
 class="midi-fader-strip-fill"
 style="height:{{fill_pct}}%"></div>
 <div id="midi-fader-strip-handle-{{idx}}"
 class="midi-fader-strip-handle"
 style="bottom:{{fill_pct}}%"></div>
 </div>
 <span class="midi-fader-strip-name">{{display_name}}</span>
 <span id="midi-fader-strip-value-{{idx}}" class="midi-fader-strip-value">{{'%.2f' % value}}<span class="midi-fader-strip-not-picked-up"{{!'' if live and not live['picked_up'] else ' data-picked-up'}}>not picked up</span></span>
 </button>
 % end
 </div>
 </div>

 % # Detail panel – server-rendered, swapped on strip click. The
 % # initial render uses ``selected_fader`` so a section re-render
 % # After per-fader save, show just-saved fader's detail
 % # (not always snap back to fader 1).
 <div id="midi-fader-detail-panel" class="group">
 % include('partials/midi_fader_detail.tpl', \
 % config=config, fader_index=selected_fader, \
 % fader=config.virtual_faders.faders[selected_fader - 1], \
 % midi_patches=midi_patches, \
 % valid_fader_midi_types=valid_fader_midi_types)
 </div>

 % # Polling driver for the live fader values while "Show live" runs (the
 % # strips render the live values server-side). The response is a flat
 % # list of OOB snippets keyed by the per-strip ids above, so ``hx-swap="none"``.
 <div hx-get="/section/midi/faders/values"
 hx-trigger="every 500ms [midiLiveActive() && pollShown(this)], midi-live from:body, poll-shown[midiLiveActive() && pollShown(this)] from:body"
 hx-swap="none"
 style="display:none"></div>

 % # ----------------------------------------------------------------
 % # Marker Faders – READ-ONLY live viz. One strip per
 % # controlled marker, driven by whichever gamepad currently
 % # controls that marker. These aren't editable here: they're
 % # auto-provisioned from ``controlled_marker_ids`` and moved by
 % # the stick, so this is purely a readout that mirrors the
 % # Virtual Faders strip graphic. Live values arrive while "Show
 % # live" runs, via OOB swaps keyed by marker id. ``defined()`` guard keeps
 % # a caller that passes no values working: it renders no strips.
 % marker_fader_values = marker_fader_values if defined('marker_fader_values') else []
 <div class="group">
 <h3 class="group-title">Marker Faders</h3>
 <button type="button" class="secondary small" data-midi-live aria-pressed="false" onclick="midiToggleLive()">Show live</button>
 % if marker_fader_values:
 <div class="midi-fader-strips" role="group" aria-label="Marker faders">
 % for entry in marker_fader_values:
 % mid = entry['marker_id']
 % fill_pct = '%g' % (max(0.0, min(1.0, entry['value'])) * 100)
 % display_name = entry['name'] or 'M%d' % mid
 % # : tint the strip with the marker's catalog
 % # colour so each read-only strip ties back to its marker on
 % # the overlay. ``+ '40'`` is a ~25% alpha (colour is a
 % # #rrggbb hex) so the strip's light text stays legible.
 % strip_color = (entry.get('color') or '#ff8000') + '40'
 <div class="midi-fader-strip midi-fader-strip--readonly"
 style="background:{{strip_color}}"
 aria-label="{{display_name}}"
 data-marker-id="{{mid}}">
 <span class="midi-fader-strip-num">{{mid}}</span>
 <div class="midi-fader-strip-track">
 <div id="marker-fader-strip-fill-{{mid}}"
 class="midi-fader-strip-fill"
 style="height:{{fill_pct}}%"></div>
 <div id="marker-fader-strip-handle-{{mid}}"
 class="midi-fader-strip-handle"
 style="bottom:{{fill_pct}}%"></div>
 </div>
 <span class="midi-fader-strip-name">{{display_name}}</span>
 <span id="marker-fader-strip-value-{{mid}}" class="midi-fader-strip-value">{{'%.2f' % entry['value']}}</span>
 </div>
 % end
 </div>
 % else:
 <p class="field-note-msg">No controlled markers yet. Add markers under Controlled markers and assign a gamepad to see their faders here.</p>
 % end

 % # Polling driver for the live marker-fader values, running only
 % # while "Show live" does. ``hx-swap="none"`` because the OOB
 % # swaps keyed by marker id do the work.
 <div hx-get="/section/midi/marker-faders/values"
 hx-trigger="every 500ms [midiLiveActive() && pollShown(this)], midi-live from:body, poll-shown[midiLiveActive() && pollShown(this)] from:body"
 hx-swap="none"
 style="display:none"></div>
 </div>

 <script>
 (function () {
     // Live values only on request, for a while: every poll costs the station a request.
     var LIVE_MS = 10000;
     // Kept on window so a re-render of the section neither ends a live view nor strands its timer.
     var live = window.__midiLive = window.__midiLive || { until: 0, timer: null };
     function label(on) {
         document.querySelectorAll('[data-midi-live]').forEach(function (button) {
             button.textContent = on ? 'Stop live' : 'Show live';
             button.setAttribute('aria-pressed', on ? 'true' : 'false');
         });
     }
     window.midiLiveActive = function () { return Date.now() < live.until; };
     window.midiToggleLive = function () {
         clearTimeout(live.timer);
         if (window.midiLiveActive()) {
             live.until = 0;
             label(false);
             return;
         }
         live.until = Date.now() + LIVE_MS;
         label(true);
         live.timer = setTimeout(function () { live.until = 0; label(false); }, LIVE_MS);
         htmx.trigger(document.body, 'midi-live');
     };
     label(window.midiLiveActive());
 })();
 </script>

</div>
