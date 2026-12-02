uint8 NONE=0
uint8 TRANSLATE=1
uint8 TURN=2
uint8 TREAD=3
uint8 STOP_MOVEMENT=4
uint8 STOP_ALL=5
uint8 NO_TARGET=0
uint8 NAMED=1
uint8 SI=2
uint8 kind
uint8 representation
# Exact capability key; empty except for NAMED.
string profile
# Only SI uses nonzero components. Frame base_link: forward, left, CCW.
float64 vx_m_s
float64 vy_m_s
float64 wz_rad_s
