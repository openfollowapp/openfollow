%# One output's axis settings. ``owner`` holds the fields, named ``<prefix>up`` / ``swap_xy`` / ``flip_x|y|z``.
% from openfollow.axes import AXES_UP_CHOICES, AXES_UP_LABELS
% _up = getattr(owner, prefix + 'up')
<details class="inline-advanced" id="{{id_prefix}}-advanced" data-adv-key="{{id_prefix}}-axes">
    <summary>Advanced</summary>
    <div class="inline-advanced-content group" id="{{id_prefix}}-axes"
         hx-get="/section/{{section}}/axes-sent-as" hx-trigger="change" hx-include="#{{id_prefix}}-axes"
         hx-target="#{{id_prefix}}-axes-sent-as" hx-swap="innerHTML">
        <h3 class="group-title">Axes</h3>
        <div class="row">
            <div class="field">
                <label for="{{id_prefix}}-axes-up">Up Axis</label>
                <select id="{{id_prefix}}-axes-up" name="{{prefix}}up">
                    % for _choice in AXES_UP_CHOICES:
                    <option value="{{_choice}}" {{'selected' if _up == _choice else ''}}>{{AXES_UP_LABELS[_choice]}}</option>
                    % end
                </select>
            </div>
            <div class="field checkbox-field">
                <label for="{{id_prefix}}-axes-swap-xy">Axis Swap</label>
                <div class="checkbox-wrap checkbox-field inline">
                    <input type="checkbox" id="{{id_prefix}}-axes-swap-xy" name="{{prefix}}swap_xy" {{'checked' if getattr(owner, prefix + 'swap_xy') else ''}}>
                    <label for="{{id_prefix}}-axes-swap-xy">Swap X and Y</label>
                </div>
            </div>
            <div class="field checkbox-field">
                <label id="{{id_prefix}}-axes-flip-label">Axis Flip</label>
                <div class="checkbox-wrap axes-flips" role="group" aria-labelledby="{{id_prefix}}-axes-flip-label">
                    % for _axis in ('x', 'y', 'z'):
                    <div class="checkbox-field inline">
                        <input type="checkbox" id="{{id_prefix}}-axes-flip-{{_axis}}" name="{{prefix}}flip_{{_axis}}" {{'checked' if getattr(owner, prefix + 'flip_' + _axis) else ''}}>
                        <label for="{{id_prefix}}-axes-flip-{{_axis}}">Flip {{_axis.upper()}}</label>
                    </div>
                    % end
                </div>
            </div>
        </div>
        <div class="row">
            <div class="field wide">
                <label id="{{id_prefix}}-axes-sent-as-label">Sent As</label>
                <div class="axes-sent-as" id="{{id_prefix}}-axes-sent-as" role="status" aria-live="polite" aria-labelledby="{{id_prefix}}-axes-sent-as-label">
                    % include('partials/axes_sent_as.tpl', axis_map=owner_axis_map)
                </div>
            </div>
        </div>
    </div>
</details>
