uint16 version
unique_identifier_msgs/UUID device_epoch
# One-use compare-and-swap token for binding/replacing a session.
unique_identifier_msgs/UUID bind_token
uint64 revision
bool exclusive_control
bool recovery_required
# 0 normal, 1 sensor fault, 2 stop all, 3 independent power cut required.
uint8 fault_level
string reason
string body_frame
MotionProfile[] profiles
# Direct transitions verified for this revision. Others need a full stop.
MotionTransition[] transitions
