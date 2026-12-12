%# The unsupported platform (platform_support.py), between a page's navigation and its panels.
% if platform_warning:
%   if platform_warning.display_manager is None:
<div class="notice error platform-warning">
    <div>{{platform_warning.title}}</div>
    <div class="notice-sub">{{platform_warning.step}}</div>
</div>
%   else:
<div class="notice error platform-warning has-help">
    <div>
        <div>{{platform_warning.title}}</div>
        <div class="notice-sub">{{platform_warning.step}}</div>
    </div>
    <button type="button" class="section-help-btn" data-help-open="desktop" aria-label="How to turn the desktop off over SSH">?</button>
</div>
%   end
% end
