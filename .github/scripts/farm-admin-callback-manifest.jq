# Transform one callback variable in each of the four original chart workloads.
# The caller compares the complete result to Helm's target manifest.
def owned:
  (.kind == "Deployment" and (.metadata.name == $r or .metadata.name == ($r+"-controller"))) or
  (.kind == "CronJob" and (.metadata.name == ($r+"-gpu-check") or .metadata.name == ($r+"-krb5-reconcile")));
def callback:
  (if .kind == "CronJob" then .spec.jobTemplate.spec.template else .spec.template end) |
  .spec.containers[].env[] | select(.name == "ADMIN_BE_INTERNAL_URL");
if ([.[] | select(owned) | [.kind,.metadata.name]] | unique | length) != 4 then
  error("expected four FARM Config Server workloads")
else
  map(if owned then
    if [callback | .value] == [$old] then (callback | .value) = $new
    else error("unexpected callback env contract") end
  else . end) |
  ( .[] | select(.kind=="Deployment" and .metadata.name==$r) | .spec.replicas ) = $replicas |
  if $gate then
    ( .[] | select(.kind=="Service" and .metadata.name=="containerssh-config-service") |
      .spec.selector["provi.dgu.ac.kr/callback-maintenance"] ) = "paused"
  else . end
end
