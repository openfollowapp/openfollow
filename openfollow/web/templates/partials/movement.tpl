% from openfollow.configuration import OUTPUT_SMOOTHING_MAX_MS, PREDICTION_HORIZON_MAX_MS, PREDICTION_RETURN_MAX_MS, SUGGESTED_PREDICTION_PROFILES
% from openfollow.web.labels import PREDICTION_REVERSAL_LABELS
% from openfollow.units import UnitSystem, format_length, format_speed, metric_echo, metric_echo_speed, unit_suffix_length, unit_suffix_speed
% _us = UnitSystem(config.ui.unit_system)
% _imp = _us is UnitSystem.IMPERIAL
% _len = unit_suffix_length(_us)
% _spd = unit_suffix_speed(_us)
<form id="movement-section" class="section {{'saved' if defined('saved') and saved else ''}}" data-fold-key="movement" data-help="movement"
      hx-post="/section/movement" hx-target="#movement-section" hx-swap="outerHTML" hx-trigger="submit">
    <input type="hidden" name="_units" value="{{config.ui.unit_system}}">
    <div class="section-head">
        <h2>Marker Movement</h2>
        <span class="section-note">Marker speed limits, default speed, default position, and control frame</span>
    </div>

    <div class="group">
        <div class="row">
            <div class="field">
                <label>Min Speed ({{_spd}})</label>
                <input id="movement-min-speed" type="{{'text' if _imp else 'number'}}" name="min_speed" value="{{format_speed(config.marker.min_speed, _us) if _imp else config.marker.min_speed}}" min="0" step="any"
                       hx-get="/api/validate/movement/min_speed" hx-trigger="blur changed delay:200ms"
                       hx-target="#movement-min-speed-error" hx-swap="innerHTML" hx-include="closest form"
                       aria-describedby="movement-min-speed-error" aria-invalid="false">
                <span id="movement-min-speed-error" class="field-error"></span>
                % if _imp:
                <small class="metric-echo">Stored: {{metric_echo_speed(config.marker.min_speed)}}</small>
                % end
            </div>
            <div class="field">
                <label>Default Speed ({{_spd}})</label>
                <input id="movement-move-speed" type="{{'text' if _imp else 'number'}}" name="move_speed" value="{{format_speed(config.marker.move_speed, _us) if _imp else config.marker.move_speed}}"
                       min="{{config.marker.min_speed}}" max="{{config.marker.max_speed}}" step="any"
                       hx-get="/api/validate/movement/move_speed" hx-trigger="blur changed delay:200ms"
                       hx-target="#movement-move-speed-error" hx-swap="innerHTML" hx-include="closest form"
                       aria-describedby="movement-move-speed-error" aria-invalid="false">
                <span id="movement-move-speed-error" class="field-error"></span>
                % if _imp:
                <small class="metric-echo">Stored: {{metric_echo_speed(config.marker.move_speed)}}</small>
                % end
            </div>
            <div class="field">
                <label>Max Speed ({{_spd}})</label>
                <input id="movement-max-speed" type="{{'text' if _imp else 'number'}}" name="max_speed" value="{{format_speed(config.marker.max_speed, _us) if _imp else config.marker.max_speed}}" min="0" step="any"
                       hx-get="/api/validate/movement/max_speed" hx-trigger="blur changed delay:200ms"
                       hx-target="#movement-max-speed-error" hx-swap="innerHTML" hx-include="closest form"
                       aria-describedby="movement-max-speed-error" aria-invalid="false">
                <span id="movement-max-speed-error" class="field-error"></span>
                % if _imp:
                <small class="metric-echo">Stored: {{metric_echo_speed(config.marker.max_speed)}}</small>
                % end
            </div>
        </div>
        <div class="row">
            <div class="field">
                <label>Default X ({{_len}}, on reset)</label>
                <input id="movement-default-pos-x" type="{{'text' if _imp else 'number'}}" name="default_pos_x" value="{{format_length(config.marker.default_pos_x, _us) if _imp else config.marker.default_pos_x}}" step="any"
                       hx-get="/api/validate/movement/default_pos_x" hx-trigger="blur changed delay:200ms"
                       hx-target="#movement-default-pos-x-error" hx-swap="innerHTML" hx-include="closest form"
                       aria-describedby="movement-default-pos-x-error" aria-invalid="false">
                <span id="movement-default-pos-x-error" class="field-error"></span>
                % if _imp:
                <small class="metric-echo">Stored: {{metric_echo(config.marker.default_pos_x)}}</small>
                % end
            </div>
            <div class="field">
                <label>Default Y ({{_len}}, on reset)</label>
                <input id="movement-default-pos-y" type="{{'text' if _imp else 'number'}}" name="default_pos_y" value="{{format_length(config.marker.default_pos_y, _us) if _imp else config.marker.default_pos_y}}" step="any"
                       hx-get="/api/validate/movement/default_pos_y" hx-trigger="blur changed delay:200ms"
                       hx-target="#movement-default-pos-y-error" hx-swap="innerHTML" hx-include="closest form"
                       aria-describedby="movement-default-pos-y-error" aria-invalid="false">
                <span id="movement-default-pos-y-error" class="field-error"></span>
                % if _imp:
                <small class="metric-echo">Stored: {{metric_echo(config.marker.default_pos_y)}}</small>
                % end
            </div>
            <div class="field">
                <label>Default Z ({{_len}}, on reset)</label>
                <input id="movement-default-pos-z" type="{{'text' if _imp else 'number'}}" name="default_pos_z" value="{{format_length(config.marker.default_pos_z, _us) if _imp else config.marker.default_pos_z}}" step="any"
                       hx-get="/api/validate/movement/default_pos_z" hx-trigger="blur changed delay:200ms"
                       hx-target="#movement-default-pos-z-error" hx-swap="innerHTML" hx-include="closest form"
                       aria-describedby="movement-default-pos-z-error" aria-invalid="false">
                <span id="movement-default-pos-z-error" class="field-error"></span>
                % if _imp:
                <small class="metric-echo">Stored: {{metric_echo(config.marker.default_pos_z)}}</small>
                % end
            </div>
        </div>
    </div>

    <div class="group">
        <h3 class="group-title">Control frame</h3>
        <div class="fields-grid">
            <div class="field">
                <label for="movement-control-frame">Control frame</label>
                <select id="movement-control-frame" name="control_frame"
                        onchange="document.getElementById('movement-control-heading-field').hidden = this.value !== 'heading'">
                    % for _value, _label in (("stage", "Stage axes"), ("heading", "Fixed heading"), ("camera", "Camera heading"), ("screen", "Screen")):
                    <option value="{{_value}}" {{'selected' if config.marker.control_frame == _value else ''}}>{{_label}}</option>
                    % end
                </select>
            </div>
            <div class="field" id="movement-control-heading-field" {{'' if config.marker.control_frame == 'heading' else 'hidden'}}>
                <label for="movement-control-heading">Heading (°)</label>
                <input id="movement-control-heading" type="number" name="control_heading" value="{{config.marker.control_heading}}" step="any"
                       hx-get="/api/validate/movement/control_heading" hx-trigger="blur changed delay:200ms"
                       hx-target="#movement-control-heading-error" hx-swap="innerHTML" hx-include="closest form"
                       aria-describedby="movement-control-heading-error" aria-invalid="false">
                <span id="movement-control-heading-error" class="field-error"></span>
            </div>
        </div>
    </div>

    <div class="group" data-feature="output_prediction">
        <h3 class="group-title">Prediction profiles</h3>
        <div class="table-scroll">
        <table class="data-table profiles-table">
            <thead>
                <tr><th scope="col">Profile</th><th scope="col">Prediction (ms)</th><th scope="col">Return time (ms)</th><th scope="col">Output smoothing (ms)</th><th scope="col">On reversal</th></tr>
            </thead>
            <tbody>
                <tr><th scope="row">Off</th><td class="cell-soft">0</td><td class="cell-soft">0</td><td class="cell-soft">0</td><td class="cell-soft">–</td></tr>
                % for _profile, _suggested in SUGGESTED_PREDICTION_PROFILES.items():
                % _title = _profile.capitalize()
                <tr>
                    <th scope="row">{{_title}}</th>
                    % for _key, _label, _hi in (("prediction_ms", "Prediction (ms)", PREDICTION_HORIZON_MAX_MS), ("return_ms", "Return time (ms)", PREDICTION_RETURN_MAX_MS), ("smoothing_ms", "Output smoothing (ms)", OUTPUT_SMOOTHING_MAX_MS)):
                    % _name = f"{_profile}_{_key}"
                    % _id = "movement-" + _name.replace("_", "-")
                    <td>
                        <input id="{{_id}}" type="number" name="{{_name}}" value="{{getattr(config.marker, _name)}}" min="0" max="{{_hi}}" step="1"
                               data-suggested="{{getattr(_suggested, _key)}}" aria-label="{{_title}}: {{_label}}"
                               hx-get="/api/validate/movement/{{_name}}" hx-trigger="blur changed delay:200ms"
                               hx-target="#{{_id}}-error" hx-swap="innerHTML" hx-include="closest form"
                               aria-describedby="{{_id}}-error" aria-invalid="false">
                        <span id="{{_id}}-error" class="field-error"></span>
                    </td>
                    % end
                    <td>
                        <select name="{{_profile}}_reversal" data-suggested="{{_suggested.reversal}}" aria-label="{{_title}}: On reversal">
                            % for _value, _label in PREDICTION_REVERSAL_LABELS.items():
                            <option value="{{_value}}" {{'selected' if getattr(config.marker, _profile + '_reversal') == _value else ''}}>{{_label}}</option>
                            % end
                        </select>
                    </td>
                </tr>
                % end
            </tbody>
        </table>
        </div>
        <div class="profiles-actions">
            <button type="button" class="secondary small"
                    onclick="restorePredictionSuggestions(this.closest('.group'))">Restore suggested values</button>
        </div>
    </div>

    <div class="actions">
        <button type="submit" class="save-btn">Save</button>
    </div>
</form>
