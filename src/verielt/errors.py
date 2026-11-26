class VerieltError(Exception):
    pass


class ContractError(VerieltError):
    pass


class PolicyError(VerieltError):
    pass


class MalformedEvidence(VerieltError):
    pass


class KeyFileError(VerieltError):
    """A key file that is missing, unreadable, not Ed25519, or would be overwritten."""


class TraceError(VerieltError):
    pass
