% # Status & Diagnostics' Storage box, polled every 10 s on its own (see partials/diagnostics.tpl).
% # ``report`` is a ``web.storage_devices.StorageReport``, or ``None`` before the first read.
% # The error box carries no role: the poll swaps it in again every time, and
% # partials/diagnostics_storage_alerts speaks it instead.
<section class="stat-panel storage-box">
    <div class="stat-panel-head">
        <h3 class="stat-panel-title">Storage</h3>
    </div>
% if report is not None:
%     for text, action in report.alerts:
    <div class="notice error">
        <div>{{text}}</div>
        <div class="notice-sub">{{action}}</div>
    </div>
%     end
    <dl class="metric-list">
%     for device in report.devices:
%         chip = device.chip
        <div class="metric-row storage-row">
            <dt class="metric-label">
                <div>{{device.name}}</div>
%         if device.stores:
                <div class="storage-stores">Stores {{', '.join(device.stores)}}</div>
%         end
            </dt>
            <dd class="metric-value{{' storage-unread' if device.free is None else ''}}">
                {{device.figures}}
%         if chip is not None:
                <span class="stat-chip {{chip[0]}}">{{chip[1]}}</span>
%         end
            </dd>
        </div>
%     end
%     if report.usb_error:
        <div class="metric-row storage-row">
            <dt class="metric-label">USB storage devices</dt>
            <dd class="metric-value storage-unread">could not be listed</dd>
        </div>
%     end
    </dl>
% end
</section>
