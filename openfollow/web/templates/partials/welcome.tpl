%# The Welcome step an in-app update opens with, before What's new: the backup the update made, then
%# where the project lives outside the station. Params: backup (``BackupNote`` or None).
% from openfollow.runtime.overlay_links import DISCORD, INSTAGRAM, link_qr_svg
<div class="welcome">
    % if backup is not None:
    <div class="notice {{'warning' if backup.level == 'warning' else 'success'}}">
        <div>{{backup.text}}</div>
        <div class="notice-sub">{{backup.step}}</div>
    </div>
    % end
    <section class="welcome-card" aria-labelledby="welcome-discord">
        {{!link_qr_svg(DISCORD)}}
        <div class="welcome-card-text">
            <h3 id="welcome-discord">OpenFollow on Discord</h3>
            <p>Ask questions and talk to other people who use OpenFollow.</p>
            <a class="btn-link btn-secondary small" href="{{DISCORD.url}}" target="_blank" rel="noopener noreferrer">Join Discord</a>
        </div>
    </section>
    <section class="welcome-card" aria-labelledby="welcome-instagram">
        {{!link_qr_svg(INSTAGRAM)}}
        <div class="welcome-card-text">
            <h3 id="welcome-instagram">What are you doing with OpenFollow?</h3>
            <p>Share your show on Instagram and tag <strong class="welcome-handle">@openfollowapp</strong>.</p>
            <a class="btn-link btn-secondary small" href="{{INSTAGRAM.url}}" target="_blank" rel="noopener noreferrer">Open Instagram</a>
        </div>
    </section>
    % include('partials/support_card.tpl', welcome=True)
</div>
