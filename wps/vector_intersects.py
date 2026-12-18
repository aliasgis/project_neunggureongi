from wps._vector_geometry import binary_process, execute_binary_predicate


PROCESS = binary_process(
    "vector.intersects", "벡터 교차 선택 (Intersects)", "Vector intersects", "intersects"
)


def execute(layer, parameters, context):
    return execute_binary_predicate(layer, parameters, context, "intersects")
