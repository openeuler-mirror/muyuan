"""Read-scoped numbers for LLMs; source identities/ranges stay internal."""

REVISION = "read-scoped-integer-node-ids-v1"


class NodeNumbers:
    def __init__(self, definitions):
        ordered = sorted(definitions, key=lambda t: (t["start_byte"], t["end_byte"], t["id"]))
        self.forward = {tag["id"]: index for index, tag in enumerate(ordered, 1)}
        self.reverse = {number: ident for ident, number in self.forward.items()}

    def node(self, tag):
        return dict(
            id=self.forward[tag["id"]],
            name=tag["name"],
            qualified=tag["qualified"],
            category=tag["category"],
            lines=[tag["start"], tag["end"]],
        )

    def decode(self, value):
        if not isinstance(value, list):
            raise ValueError("expected_integer_node_list")
        # bool is a subclass of int in Python; it is not a node number.
        if any(type(number) is not int or number not in self.reverse for number in value):
            raise ValueError("unknown_or_noninteger_node_number")
        return [self.reverse[number] for number in value]

    def manifest(self):
        return dict(
            revision=REVISION,
            scope="one-read-snapshot",
            numbers={str(n): ident for n, ident in self.reverse.items()},
            expose_lines=True,
        )
