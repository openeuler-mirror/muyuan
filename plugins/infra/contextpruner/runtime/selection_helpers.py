"""Range and definition helpers shared by selection and preselection."""


def merge(ranges):
    output = []
    for a, b in sorted(ranges):
        if a > b:
            continue
        if output and a <= output[-1][1] + 1:
            output[-1][1] = max(output[-1][1], b)
        else:
            output.append([a, b])
    return output


def complement(ranges, start, end):
    result, cursor = [], start
    for a, b in merge(ranges):
        if a > cursor:
            result.append([cursor, a - 1])
        cursor = max(cursor, b + 1)
    if cursor <= end:
        result.append([cursor, end])
    return result


def omission_ranges(dropped, data):
    """Join deleted neighbors only across blank separators, never source/comments."""
    lines = data.split(b"\n")
    output, separators = [], []
    for a, b in merge([(tag["start"], tag["end"]) for tag in dropped]):
        if output and all(not line.strip() for line in lines[output[-1][1] : a - 1]):
            if a > output[-1][1] + 1:
                separators.append([output[-1][1] + 1, a - 1])
            output[-1][1] = b
        else:
            output.append([a, b])
    return output, separators


def metadata(tag):
    return {
        key: tag[key] for key in ("id", "name", "qualified", "category", "path", "start", "end")
    }


def covers(outer, inner):
    return outer["start_byte"] <= inner["start_byte"] and inner["end_byte"] <= outer["end_byte"]


def protected_ranges(record):
    ranges = record.get("protected_ranges") or []
    if any(
        not isinstance(r, list)
        or len(r) != 2
        or any(type(v) is not int for v in r)
        or not record["start"] <= r[0] <= r[1] <= record["end"]
        for r in ranges
    ):
        raise ValueError("Invalid protected source range")
    return ranges
