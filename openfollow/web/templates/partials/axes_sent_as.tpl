<div class="axes-sent-as" id="{{id_prefix}}-axes-sent-as" role="status" aria-live="polite">
    % for _wire, _direction in axis_map.sent_as():
    <span>{{_wire}} = <strong>{{_direction}}</strong></span>
    % end
</div>
