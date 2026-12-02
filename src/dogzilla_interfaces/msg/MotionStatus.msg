MotionSession session
# Published even while unbound: current C startup identity and bind token.
unique_identifier_msgs/UUID bind_token
uint64 sequence
bool ready
bool recovery_required
unique_identifier_msgs/UUID operation_id
unique_identifier_msgs/UUID last_command_id
unique_identifier_msgs/UUID last_receipt_event_id
# All active holds/alerts, including concurrent conditions.
MotionAlert[] alerts
# Pending rear prompt, nil means no acknowledgement outstanding.
unique_identifier_msgs/UUID pending_rear_ack
bool hide_forward_key
# Last accepted radar confirmation and C-local remaining lifetime at publication.
unique_identifier_msgs/UUID radar_permission_id
string radar_fault_class
uint64 radar_permission_remaining_ns
string reason
