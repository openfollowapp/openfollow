%# Surface Lock switch, in Station Settings. Applies on change; polled, and
%# fetched again on every change, so a lock made elsewhere shows here too.
% _locked = get('surface_locked', False)
<div id="general-surface-lock-section" hx-get="/section/surface-lock/switch" hx-trigger="every 5s [pollShown(this)], poll-shown[pollShown(this)] from:body, surface-lock-changed from:body" hx-swap="outerHTML" hx-sync="this:replace">
<form hx-post="/section/surface-lock" hx-trigger="change" hx-swap="none">
    <div class="group">
        <div class="row">
            <div class="field checkbox-field">
                <label for="general-surface-lock">Surface Lock</label>
                <div class="checkbox-wrap checkbox-field inline">
                    <input type="checkbox" id="general-surface-lock" name="surface_locked" {{'checked' if _locked else ''}}>
                    <label for="general-surface-lock">Lock local controls</label>
                </div>
            </div>
        </div>
    </div>
</form>
</div>
