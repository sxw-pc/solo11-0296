def shape(body, **fields):
    if not isinstance(body, dict) or set(body) != set(fields):
        raise ValueError(f"expected body fields: {', '.join(fields)}")
    for key, rule in fields.items():
        rule(body[key], key)


def text(value, key):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be nonempty text")


def number(low=0, high=1_000_000_000):
    def check(value, key):
        if type(value) != int or not low <= value <= high:
            raise ValueError(f"{key} must be an integer in [{low}, {high}]")
    return check


def one_of(*values):
    def check(value, key):
        if value not in values:
            raise ValueError(f"{key} must be one of {values}")
    return check


def flag(value, key):
    if type(value) != bool:
        raise ValueError(f"{key} must be a boolean")


def choices(value, key):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{key} must be a nonempty array")
    for item in value:
        text(item, key)
    if len(set(value)) != len(value):
        raise ValueError(f"duplicate {key}")


def ordered(body, low, high):
    if body[low] >= body[high]:
        raise ValueError(f"{low} must precede {high}")
