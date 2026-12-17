% if list_polls:
% hold = "pollShown(this) && !this.matches(':focus-within') && document.getElementById('modal-root').hidden"
<div class="group" id="recording-list" hx-get="/section/recording/list?key={{rows_key(recordings)}}"
     hx-trigger="every 5s [{{hold}}], poll-shown[{{hold}}] from:body"
     hx-target="this" hx-swap="outerHTML">
% else:
<div class="group" id="recording-list">
% end
    <h3 class="group-title">Recordings</h3>
    % if recordings is None:
    <div class="notice error" role="alert">The recordings on this station cannot be read.<div class="notice-sub">Check the recording disk.</div></div>
    % elif not recordings:
    <p class="backups-empty">No recordings are saved on this station yet.</p>
    % else:
    <div class="backups-table-wrap">
        <table class="data-table backups-table">
            <thead>
                <tr>
                    <th scope="col">Started</th>
                    <th scope="col">Duration</th>
                    <th scope="col">Files</th>
                    <th scope="col">Size</th>
                    <th scope="col">Ended</th>
                    <th scope="col"><span class="visually-hidden">Actions</span></th>
                </tr>
            </thead>
            <tbody>
                % for row in recordings:
                <tr>
                    <td class="backup-made">{{row.started}}</td>
                    <td>{{row.duration}}</td>
                    <td>{{row.files}}</td>
                    <td>{{row.size}}</td>
                    <td><span class="stat-chip {{row.ended_level}}">{{row.ended}}</span></td>
                    <td class="row-actions">
                        <span class="rec-acts">
                            <a class="btn-link btn-secondary small" href="/recordings/{{row.name}}.zip" download>Download</a>
                            <button type="button" class="btn-secondary small" hx-post="/section/recording/delete"
                                    hx-vals='{"name": "{{row.name}}"}' hx-target="#recording-body" hx-swap="innerHTML"
                                    hx-confirm="{{row.delete_question}}" data-confirm-title="Delete recording?"
                                    data-confirm-label="Delete" data-confirm-danger data-error-lead="Not deleted.">Delete…</button>
                        </span>
                    </td>
                </tr>
                % end
            </tbody>
        </table>
    </div>
    % end
</div>
