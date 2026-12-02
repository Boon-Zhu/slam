MotionSession session
# New per publication of a fresh decision, same on a retry.
uint64 sequence
unique_identifier_msgs/UUID command_id
unique_identifier_msgs/UUID operation_id
# Stable for uninterrupted execution; refreshed commands may share this ID.
unique_identifier_msgs/UUID segment_id
uint64 capability_revision
MotionTarget target
MotionLease lease
# Stops fence all commands through this sequence in this session.
uint64 stop_through_sequence
# Last command and segment being stopped; nil if unknown during recovery.
unique_identifier_msgs/UUID stopped_command_id
unique_identifier_msgs/UUID stopped_segment_id
uint8 stopped_kind
# STOP_MOVEMENT: explicit intended successor (NONE or TREAD).
uint8 successor_kind
# Stable reason e.g. CLEAR, OBSTACLE, REAR_TOO_CLOSE or INPUT_TIMEOUT.
string reason
