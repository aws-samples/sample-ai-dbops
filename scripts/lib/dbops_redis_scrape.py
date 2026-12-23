"""Redis and Valkey per-target Prometheus scrape cadence relabel rules."""

import argparse


_ANNOTATIONS = {
    "endpoints": "__meta_kubernetes_pod_annotation_dbops_aws_scrape_",
    "pod": "__meta_kubernetes_pod_annotation_dbops_aws_scrape_",
}
_PAIR_REGEX = "((?:[1-9]|[1-5][0-9]|60)s);((?:[1-9]|[1-5][0-9]|60)s)"


def redis_scrape_relabel(source="endpoints", indent=8):
    if not isinstance(source, str) or source not in _ANNOTATIONS or type(indent) is not int or not 0 <= indent <= 24:
        raise ValueError("Redis scrape relabel source or indentation is invalid")
    prefix = _ANNOTATIONS[source]
    lines = []
    for target, replacement in (("interval", "$1"), ("timeout", "$2")):
        lines.extend((
            "- source_labels: [%sinterval, %stimeout]" % (prefix, prefix),
            "  regex: '%s'" % _PAIR_REGEX,
            "  replacement: '%s'" % replacement,
            "  target_label: __scrape_%s__" % target,
        ))
    return "\n".join(" " * indent + line for line in lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=sorted(_ANNOTATIONS))
    parser.add_argument("--indent", type=int, default=8)
    args = parser.parse_args(argv)
    print(redis_scrape_relabel(args.source, args.indent), end="")


if __name__ == "__main__":
    main()
