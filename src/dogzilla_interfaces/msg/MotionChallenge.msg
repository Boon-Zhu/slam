uint8 INPUT=1
uint8 COMMAND=2
uint8 CONFIRMATION=3
MotionSession session
uint8 purpose
# Unique token issued by the receiver; local issue time retained by issuer.
unique_identifier_msgs/UUID token
# Receiver-local validity window starting at issue; zero is unusable.
uint64 window_ns
