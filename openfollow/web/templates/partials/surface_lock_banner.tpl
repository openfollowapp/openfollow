%# The Surface Lock banner under every page's header, polled so a lock made
%# elsewhere (the station, OSC, the API) shows without a reload.
% _locked = get('surface_locked', False)
<div id="surface-lock-banner" hx-get="/section/surface-lock/banner" hx-trigger="every 5s [pollShown(this)], poll-shown[pollShown(this)] from:body" hx-swap="outerHTML"{{!' hx-swap-oob="true"' if get('oob', False) else ''}}>
% if _locked:
<div class="notice surface-lock-banner" role="status">
    <div>Surface locked<div class="notice-sub">Keyboard, mouse, controllers and MIDI at this station do nothing.</div></div>
    <button type="button" class="secondary small" hx-post="/section/surface-lock" hx-swap="none">Unlock</button>
</div>
% end
</div>
