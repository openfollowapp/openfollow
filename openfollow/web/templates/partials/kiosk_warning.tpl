%# The kiosk session fell back (kiosk_display.py), beside the unsupported-platform box.
% if kiosk_warning:
<div class="notice {{'error' if kiosk_warning.level == 'error' else 'warning'}} kiosk-warning">
    <div>
        <div>{{kiosk_warning.title}}</div>
        <div class="notice-sub">{{kiosk_warning.step}}</div>
    </div>
    <button type="button" class="section-help-btn" data-help-open="kiosk-display" aria-label="How to get the Operator Screen back">?</button>
</div>
% end
