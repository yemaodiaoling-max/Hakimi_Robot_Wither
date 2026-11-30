"""Compatibility entry point for previously queued Flash recovery workers."""


def main():
    # This retired worker has no model to recover. Leases expire on their own.
    return


if __name__ == '__main__':
    main()
