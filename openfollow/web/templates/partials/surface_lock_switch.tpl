%# Surface Lock control, in Station Settings. Applies on change; polled, and
%# fetched again on every change, so a lock made elsewhere shows here too.
%# The form syncs on itself: inheriting the wrapper's sync, the refetch its own
%# event starts would abort the post before it swaps in the banner.
% _locked = get('surface_locked', False)
<div id="general-surface-lock-section" hx-get="/section/surface-lock/switch" hx-trigger="every 5s [pollShown(this)], poll-shown[pollShown(this)] from:body, surface-lock-changed from:body" hx-swap="outerHTML" hx-sync="this:replace">
<form hx-post="/section/surface-lock" hx-trigger="change" hx-swap="none" hx-sync="this:replace">
    <div class="group">
        <div class="row">
            <div class="field">
                <label id="general-surface-lock-label">Surface Lock</label>
                <div class="seg-toggle" id="general-surface-lock" role="radiogroup" aria-labelledby="general-surface-lock-label">
                    <label class="seg-option">
                        <input type="radio" name="surface_locked" value="false" {{'' if _locked else 'checked'}}>
                        <span><strong>Unlocked</strong></span>
                    </label>
                    <label class="seg-option">
                        <input type="radio" name="surface_locked" value="true" {{'checked' if _locked else ''}}>
                        <span><strong>Locked</strong></span>
                    </label>
                </div>
            </div>
        </div>
    </div>
</form>
</div>
