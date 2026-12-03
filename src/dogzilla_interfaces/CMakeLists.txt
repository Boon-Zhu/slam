cmake_minimum_required(VERSION 3.8)
project(dogzilla_interfaces)

find_package(ament_cmake REQUIRED)
find_package(rosidl_default_generators REQUIRED)
find_package(std_msgs REQUIRED)
find_package(unique_identifier_msgs REQUIRED)

rosidl_generate_interfaces(${PROJECT_NAME}
  "msg/MotionSession.msg"
  "msg/MotionTarget.msg"
  "msg/MotionChallenge.msg"
  "msg/MotionLease.msg"
  "msg/MotionAlert.msg"
  "msg/OperationInput.msg"
  "msg/MotionProfile.msg"
  "msg/MotionTransition.msg"
  "msg/MotionCapabilities.msg"
  "msg/MotionCommand.msg"
  "msg/AxisWrite.msg"
  "msg/MotionReceipt.msg"
  "msg/RadarHealth.msg"
  "msg/MotionStatus.msg"
  "srv/BindMotionSession.srv"
  "srv/OperatorEvent.srv"
  "srv/MappingMutation.srv"
  "srv/MappingQuery.srv"
  DEPENDENCIES std_msgs unique_identifier_msgs
)
ament_export_dependencies(rosidl_default_runtime)
ament_package()
