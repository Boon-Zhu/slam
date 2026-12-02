uint8 NEUTRAL=0
uint8 DIRECT_HUMAN=1
uint8 IMAGE_AGENT=2
MotionSession session
# Increases on each full snapshot, including fresh repeats of held input.
uint64 sequence
# One continuous operation; nil only on neutral/release.
unique_identifier_msgs/UUID operation_id
uint8 observation_mode
bool translation_valid
MotionTarget translation
bool rotation_valid
MotionTarget rotation
MotionLease lease
# Non-nil for image-dependent operations: the admitted observation.
unique_identifier_msgs/UUID observation_id
# Complete set of external holds asserted by D, including mapping/save/image.
MotionAlert[] external_holds
