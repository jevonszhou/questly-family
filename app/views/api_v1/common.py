from flask import abort, g, request


def require_member(role=None):
    if not g.user:
        abort(401)
    if g.user["role"] not in ("parent", "kid") or (role and g.user["role"] != role):
        abort(403)


def payload(*allowed):
    if not request.is_json:
        abort(415)
    data = request.get_json()
    if not isinstance(data, dict) or data.keys() - set(allowed):
        abort(422, "请求字段无效。")
    return data


def string(data, key, length, *, optional=False, strip=True):
    value = data.get(key, "" if optional else None)
    if not isinstance(value, str) or len(value) > length:
        abort(422)
    if strip:
        value = value.strip()
    if not value and not optional:
        abort(422)
    return value


def integer(data, key, minimum, maximum):
    value = data.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        abort(422)
    return value
