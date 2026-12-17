%# Speaks the Storage box's error boxes, which carry no role of their own. It sits outside
%# the box's swap and is swapped out of band only when its text changed: the poll sends
%# the key it holds, so each change is announced once.
<div id="diagnostics-storage-alerts" class="visually-hidden" role="alert" aria-live="assertive" aria-atomic="true"{{!' hx-swap-oob="true"' if oob else ''}}>
    <input type="hidden" id="diagnostics-storage-key" name="key" value="{{key}}">
% for text, action in alerts:
    <p>{{text}} {{action}}</p>
% end
</div>
