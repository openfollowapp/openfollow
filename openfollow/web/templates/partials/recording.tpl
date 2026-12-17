<div id="recording-section" class="section" data-feature="recording" data-fold-key="recording" data-help="recording">
    <div class="section-head">
        <h2>Recording <span class="badge-experimental">Experimental</span></h2>
        <span class="section-note">Camera stream and marker positions on this station</span>
    </div>
    <div id="recording-body">
% include('partials/recording_body.tpl', recorder=recorder, recordings=recordings)
    </div>
    <script>
    // The browser's clock time with its offset: what a recording is named and timed by.
    window.recordingStartedAt = window.recordingStartedAt || function () {
        const now = new Date();
        const pad = (n, width = 2) => String(Math.abs(n)).padStart(width, '0');
        const offset = -now.getTimezoneOffset();
        return now.getFullYear() + '-' + pad(now.getMonth() + 1) + '-' + pad(now.getDate())
            + 'T' + pad(now.getHours()) + ':' + pad(now.getMinutes()) + ':' + pad(now.getSeconds())
            + '.' + pad(now.getMilliseconds(), 3)
            + (offset < 0 ? '-' : '+') + pad(Math.trunc(offset / 60)) + ':' + pad(offset % 60);
    };
    </script>
</div>
