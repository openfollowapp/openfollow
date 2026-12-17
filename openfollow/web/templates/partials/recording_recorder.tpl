% if notes != 'none':
<div id="recording-notices"{{!' hx-swap-oob="true"' if notes == 'oob' else ''}}>
    % for notice in recorder.notices:
    <div class="notice {{notice.level}}" role="{{'alert' if notice.level == 'error' else 'status'}}">{{notice.text}}<div class="notice-sub">{{notice.sub}}</div></div>
    % end
</div>
% end
% if recorder.polls:
<div id="recording-recorder" hx-get="/section/recording/recorder?key={{recorder.key}}&amp;act={{recorder.actions_key}}&amp;notes={{recorder.notices_key}}"
     hx-trigger="every 1s [pollShown(this)], poll-shown[pollShown(this)] from:body"
     hx-target="this" hx-swap="outerHTML">
% else:
<div id="recording-recorder">
% end
    <div class="rec-status">
        <span class="stat-chip {{recorder.chip_level}}">{{recorder.chip}}</span>
        <div class="rec-lines">
            % for line in recorder.lines:
            <div>{{line}}</div>
            % end
        </div>
    </div>
</div>
% if actions != 'none':
<div class="actions" id="recording-actions"{{!' hx-swap-oob="true"' if actions == 'oob' else ''}}>
    % if recorder.running:
    <button type="button" class="save-btn" hx-post="/section/recording/stop" hx-target="#recording-body"
            hx-swap="innerHTML" data-error-lead="Not stopped.">Stop Recording</button>
    % else:
    <button type="button" class="save-btn" hx-post="/section/recording/start" hx-target="#recording-body"
            hx-swap="innerHTML" hx-vals='js:{started_at: window.recordingStartedAt()}' data-error-lead="Not started."{{!'' if recorder.can_act else ' disabled'}}>Start Recording</button>
    % end
</div>
% end
