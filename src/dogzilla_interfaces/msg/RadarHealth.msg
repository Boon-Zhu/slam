uint8 UNKNOWN=0
uint8 HEALTHY=1
uint8 FAULT=2
unique_identifier_msgs/UUID device_epoch
uint64 sequence
# Header of the scan assessed, copied as received. See has_scan.
bool has_scan
std_msgs/Header scan_header
uint8 health
# One ID per fault episode, nil while healthy.
unique_identifier_msgs/UUID fault_id
# Machine-readable class shared across recurrences of the same fault.
string fault_class
uint32 valid_rays
uint32 zero_rays
uint32 nan_rays
uint32 other_invalid_rays
float32 max_invalid_arc_rad
# Example: NO_SCAN, COVERAGE_INVALID, DRIVER_EXIT, STALE_SCAN.
string reason
