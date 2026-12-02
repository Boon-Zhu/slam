uint8 OBSERVED=1
uint8 ADOPTED=2
uint8 READY=3
# One exact named target or calibrated SI point.
MotionTarget target
uint8 availability
# Revision-scoped conditions, evidence reference, axes cleared for this target.
string conditions
string evidence_ref
uint8 axis_mask
# Upper bound supported for one continuous segment, 0 means unconfigured.
uint64 max_segment_ns
