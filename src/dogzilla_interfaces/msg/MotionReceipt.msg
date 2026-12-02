uint8 RECEIVED=1
uint8 ACCEPTED=2
uint8 CALL_RETURNED=3
uint8 WRITTEN=4
uint8 FAILED=5
uint8 UNKNOWN=6
uint8 REJECTED=7
uint8 DEVICE_ACK=8
MotionSession session
unique_identifier_msgs/UUID event_id
unique_identifier_msgs/UUID command_id
uint64 command_sequence
uint64 capability_revision
# Fence applied by this stop; zero on ordinary execution.
uint64 stop_through_sequence
unique_identifier_msgs/UUID operation_id
unique_identifier_msgs/UUID segment_id
unique_identifier_msgs/UUID stopped_command_id
unique_identifier_msgs/UUID stopped_segment_id
uint8 stopped_kind
# MotionTarget.NONE / STOP_MOVEMENT / STOP_ALL.
uint8 stop_scope
uint8 stage
# True for locally generated watchdog/expiry/recovery stops initiated by A.
bool device_initiated
# Times are monotonic in the device epoch, ns. Zero if not available.
uint64 begin_ns
uint64 end_ns
AxisWrite[] writes
string reason
