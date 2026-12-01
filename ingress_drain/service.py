from . import capacity, commitment, disposition, placement, sessions

VALIDATORS = {
    'session_agreement': sessions.agreement, 'checkpoint_attestation': sessions.checkpoint,
    'resume_claim': sessions.claim, 'restore_receipt': sessions.restore,
    'resume_activation': sessions.activation, 'listener_cohort': placement.cohort,
    'listener_event': placement.listener_event, 'handover_plan': placement.plan,
    'stream_request': commitment.request, 'request_observation': commitment.observation,
    'capacity_profile': capacity.profile, 'stream_occupancy': capacity.occupancy,
    'migration_footprint': capacity.footprint, 'fault_scenario': capacity.fault_scenario,
    'source_release': capacity.source_release,
}

OPERATIONS = {
    'session': (sessions.inspect, 1), 'placement': (placement.place, 3),
    'handover': (placement.handover, 1), 'request': (commitment.examine, 1),
    'disposition': (disposition.decide, 2), 'capacity': (capacity.cohort_report, 1),
}


def dispatch(view, query):
    if not isinstance(query, list) or not query or not isinstance(query[0], str) or query[0] not in OPERATIONS:
        raise ValueError('invalid decision operation')
    op, *args = query
    operation, leading = OPERATIONS[op]
    trailing = 1 if op == 'disposition' else 0
    if (len(args) != leading + 1 + trailing or not all(isinstance(s, str) for s in args[:leading])
            or type(args[leading]) != int or args[leading] < 0
            or (trailing and args[-1] not in ('resume', 'drain'))):
        raise ValueError('invalid decision arguments')
    return operation(view, *args)
