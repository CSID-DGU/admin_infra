# Master Admin ACTIVE 선언 정본과 배포 경계

## 결론

`deploy-master-admin-active.yaml`은 현재 ACTIVE Admin을 재현하기 위한 수동 배포 경로다. PR 또는 `main` merge만으로는 배포하지 않는다. `deploy`는 보호된 `master-admin-image-publish` environment 승인 후에만 GitHub-hosted runner가 private BE/FE 소스를 빌드해 외부 Docker Hub에 게시하고, 별도 `master-admin-active` environment 승인 후 전용 Master runner만 Helm upgrade를 수행한다. `probe`는 이미지를 게시하지 않는다.

이 경로를 최초 사용하기 전에는 아래 GitHub 운영 설정을 별도로 완료하고 증적해야 한다. 저장소 코드만 merge해도 이 설정은 자동으로 바뀌지 않는다.

1. `provi-master-deploy` runner group의 repository/workflow allowlist를 `deploy-master-admin-active.yaml@refs/heads/main`으로 제한한다.
2. `master-admin-image-publish` environment를 만들고 `main` branch 제한·필수 reviewer를 설정한다. private source의 외부 Docker Hub 전송 승인 경계이며 Docker credential은 이 environment에만 둔다.
3. `master-admin-active` environment를 만들고 `main` branch 제한과 필수 reviewer를 설정한다.
4. 역사적 `deploy-master-admin.yaml` RESTORE/SHADOW 경로를 runner allowlist에서 제거하고 비활성화한다.
5. 과거 zero-job ghost 또는 queued run이 없는지 확인한다. 새 workflow는 이를 취소하거나 삭제하지 않는다.
6. 전용 runner는 평상시 offline/gated로 유지하고, 검토된 run을 승인할 때만 제한적으로 활성화한다.

## 배포 입력과 처리 순서

- `reviewed_workflow_sha`: 현재 `admin_infra` 보호 `main`의 workflow commit
- `chart_sha`: `admin_infra-proposed` 보호 `main`에 merge된 chart commit
- `backend_sha`: `admin_be` 보호 `main`에 merge된 commit
- `frontend_sha`: `admin_fe` 보호 `main`에 merge된 commit

workflow는 네 SHA가 정확한 40자리인지 확인하고 chart/BE/FE SHA가 각 원격 `main`의 ancestor인지 검증한다. `probe`는 Git에 남은 이전 image pin을 새 source provenance와 거짓으로 결합하지 않는다. 현재 Helm stored values의 source SHA·digest와 live Deployment image가 입력 SHA와 일치할 때만 그 identity로 server-side dry-run과 실제 live diff를 수행한다. diff가 있으면 `kubectl diff` 종료 코드 1을 정상 관찰 결과로 보고, API/tool 오류(2 이상)만 실패한다.

현재 live는 역사적 Helm revision 19의 old application Secret/no-LAB manifest에 v3 Secret과 LAB mount가 수동 보정된 상태다. 따라서 rev19를 정상 deploy의 안전한 rollback target으로 보지 않는다. 최초 1회는 `adopt`를 사용하되, 배포 전 deployed revision=19와 검토 시점의 비밀값 없는 stored-values/manifest SHA-256을 모두 확인하고 exact historical drift(old Secret, LAB credential/datastore marker 누락) 및 현 live source/image까지 일치할 때만 진행한다. 새 chart는 현 image를 그대로 유지하면서 Helm 4 server-side field ownership을 수렴한다. 수렴 실패 시 stale revision이 Ready가 되기를 기다리지 않고 즉시 rollback API 반영 후 UID·fresh resourceVersion CAS로 실행 전 Backend/Frontend/NetworkPolicy/release contract를 복원하며, 데이터스토어 identity까지 다시 비교한다. 성공 시에도 full-replace server dry-run으로 만든 순수 desired application body와 live를 exact 비교하므로 다른 field manager의 누락 필드가 남은 상태를 성공으로 인정하지 않는다. 수렴이 완료된 canonical revision에서만 `deploy`가 열린다. `deploy`는 image-publish 승인과 BE/FE 테스트 후 source SHA tag와 registry digest로 이미지를 봉인하고 atomic Helm `upgrade`를 수행한다.

FE 기본 `nginx.conf`의 FARM 서비스 주소는 이미지 build 전에 정확히 한 번 Master 내부 `master-admin-backend.provi-admin.svc.cluster.local`로 치환하고 결과를 검증한다.

## 저장소별 현재 GitHub Actions 구조

- `admin_be`: PR/main CI가 Gradle build를 실행한다. 기존 main image job은 `admin-prod-exp` 이미지만 게시하며 Master ACTIVE를 자동 배포하지 않는다.
- `admin_fe`: PR/main CI가 pnpm lint/build/test를 실행한다. 기존 CI에는 Master image 게시나 Kubernetes 배포 단계가 없다.
- `admin_infra-proposed` Config Server: 보호 태그/commit으로 GitHub-hosted runner가 image를 만들고, FARM/LAB workflow의 source·image contract가 통과한 뒤 각각 `provi-farm-mgmt-deploy`, `provi-lab-mgmt-deploy` 제한 runner가 대상 클러스터에 배포한다.
- `admin_infra` Master Admin: 이 문서의 workflow만 BE/FE immutable image build와 ACTIVE Helm upgrade를 연결한다. build는 GitHub-hosted runner, live API/Helm 작업은 `provi-master-deploy` runner가 맡는다.

따라서 BE/FE/Config Server PR을 merge했다는 사실만으로 Master Admin 또는 FARM/LAB runtime이 갱신되지는 않는다. 각 배포 workflow에 보호된 source identity와 image digest를 입력하고 environment 승인을 거쳐야 한다.

## Secret과 데이터스토어 경계

Secret 값은 GitHub, Helm values, release history에 기록하지 않는다. 이미 존재하는 application v3, database, FARM readonly, LAB readonly Secret의 이름·namespace·type·immutable·ownerReference·key 집합과 `.data` canonical SHA-256만 live API에서 확인한다.

애플리케이션 chart provenance와 데이터스토어 provenance를 분리한다. MySQL/Redis는 검증된 `ff1e93176f136da74b9c26ad493e2ae50ad3e584` Pod-template identity를 유지하며, 배포 전후 StatefulSet UID/generation/전체 API-defaulted Pod spec, Service, PVC/PV identity와 binding, MySQL/Redis Pod UID가 모두 동일해야 한다. 이 경계가 어긋나면 배포하지 않거나, Helm 이후라면 캡처한 직전 deployed revision으로 rollback한다. rollback 후에도 직전 values·manifest, 앱 readiness, StatefulSet/Service/PVC/PV/Pod identity를 재검증한다.

Helm이 ingress-controller → frontend TCP/8080 NetworkPolicy를 소유하는 것이 확인된 후에만 Phase 8-B의 동등 standalone policy를 canonical JSON과 UID precondition으로 제거한다. 이 정리는 Helm postcondition/rollback transaction을 완료하고 trap을 해제한 뒤 수행하므로, 정리 후 API 관찰이 실패해도 과거 port-80 revision으로 rollback하지 않는다.

## 필요한 외부 설정

- `master-admin-image-publish` environment secrets: `DOCKER_USERNAME`, `DOCKER_PASSWORD`
- `master-admin-active` environment secrets: `MASTER_ADMIN_APPLICATION_SECRET_DATA_SHA256`, `MASTER_ADMIN_DATABASE_SECRET_DATA_SHA256`, `MASTER_ADMIN_FARM_READONLY_DATA_SHA256`, `MASTER_ADMIN_LAB_READONLY_DATA_SHA256`. 각 값은 운영자가 live Secret을 값 출력 없이 `jq -cS '.data' | sha256sum`으로 검증해 등록하며, 공개 저장소 코드에는 secret-derived hash를 커밋하지 않는다.
- Master namespace의 네 immutable Secret과 고정된 data hash
- root 소유 `/etc/kubernetes/provi-master-ci-deployer.conf`
- FARM namespace-scoped readonly kubeconfig가 production `ailab-operation`의 Pods를 조회할 RBAC
- 전용 Master runner의 Helm, kubectl, jq 접근 권한. Docker build/push는 image-publish 승인 후 GitHub-hosted runner에서만 수행한다.
