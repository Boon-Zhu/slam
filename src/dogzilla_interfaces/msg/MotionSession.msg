# Protocol major. This specification requires 1.
uint16 version
# Random UUID for one explicit ownership binding; nil only in unbound status.
unique_identifier_msgs/UUID session_id
# Fresh UUIDs on process start; never persisted across restart.
unique_identifier_msgs/UUID operator_epoch
unique_identifier_msgs/UUID protection_epoch
unique_identifier_msgs/UUID device_epoch
# D-assigned identity of the owning endpoint connection (GUI or CLI).
unique_identifier_msgs/UUID owner_id
