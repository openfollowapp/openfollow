%# Support OpenFollow card: in full on About, one of the three cards of the Welcome step (``welcome``).
%# Params: welcome.
% from openfollow.runtime.overlay_links import SUPPORT, link_qr_svg
% heart = '<svg class="support-heart" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M12 21s-7.6-4.7-9.7-9.5C.8 8.1 3 4 6.9 4c2.1 0 3.6 1.1 5.1 3 1.5-1.9 3-3 5.1-3 3.9 0 6.1 4.1 4.6 7.5C19.6 16.3 12 21 12 21z"/></svg>'
% request = 'OpenFollow is free, non-commercial software without outside funding. If it is useful for you or your work, please consider donating to support its development.'
% if welcome:
<section class="support-card" aria-labelledby="welcome-support">
    {{!link_qr_svg(SUPPORT)}}
    <div class="welcome-card-text">
        <h3 id="welcome-support">{{!heart}}Support OpenFollow</h3>
        <p>{{request}}</p>
        <a class="btn-link btn-secondary small" href="{{SUPPORT.url}}" target="_blank" rel="noopener noreferrer">Donate</a>
    </div>
</section>
% else:
<aside class="support-card" aria-label="Support OpenFollow">
    {{!link_qr_svg(SUPPORT)}}
    <div class="support-card-text">
        <span class="support-card-eyebrow">{{!heart}}Support OpenFollow</span>
        <p>{{request}}</p>
        <a class="support-card-url" href="{{SUPPORT.url}}" target="_blank" rel="noopener noreferrer">{{SUPPORT.url.split('//', 1)[1]}}</a>
    </div>
</aside>
% end
