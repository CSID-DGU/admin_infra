# Helm owns the Pod template. The Deployment controller assigns the revision
# after rollout, so derive its expected value from the ready, owned ReplicaSet.
def controller_revision($deployment):
  $deployment.metadata.uid as $uid |
  [$replicasets[0].items[] |
   select(.metadata.deletionTimestamp == null and
          any(.metadata.ownerReferences[]?;
              .controller == true and .kind == "Deployment" and .uid == $uid) and
          .spec.replicas > 0 and .status.readyReplicas == .spec.replicas and
          .spec.replicas == $deployment.spec.replicas)] as $active |
  if ($active | length) != 1 then error("expected one ready ReplicaSet for " + $deployment.metadata.name)
  else
    $active[0].metadata.annotations["deployment.kubernetes.io/revision"] |
    if type == "string" and test("^[1-9][0-9]*$") then .
    else error("invalid ReplicaSet revision for " + $deployment.metadata.name) end
  end;

map(if .kind == "Deployment" then
      .metadata.name as $name |
      (first($deployments[0].items[] | select(.metadata.name == $name))
       // error("missing live Deployment " + $name)) as $live |
      controller_revision($live) as $revision |
      if (.metadata.annotations | has("deployment.kubernetes.io/revision"))
         and .metadata.annotations["deployment.kubernetes.io/revision"] != $revision then
        error("rendered Deployment revision conflicts with its ready ReplicaSet: " + $name)
      else .metadata.annotations["deployment.kubernetes.io/revision"] = $revision end
    else . end)
