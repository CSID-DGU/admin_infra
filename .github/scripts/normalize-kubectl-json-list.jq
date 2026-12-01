# kubectl은 여러 YAML 문서를 -o json으로 출력할 때 버전에 따라 단일 List 또는
# 연속된 JSON object를 반환할 수 있다. 두 형식을 모두 하나의 명시적 List로 만든다.
{
  apiVersion: "v1",
  kind: "List",
  items: [
    .[] |
    if (type == "object" and .kind == "List" and (.items | type) == "array") then
      .items[]
    else
      .
    end
  ]
}
