// A separate process contains malformed-input failures in Cartographer's reader.
#include <iostream>
#include <sys/resource.h>
#include "ament_index_cpp/get_package_share_directory.hpp"
#include "cartographer/mapping/map_builder.h"
#include "cartographer_ros/node_options.h"

int main(int argc, char** argv) {
  if (argc != 2) return 2;
  const rlimit no_core{0, 0};
  if (::setrlimit(RLIMIT_CORE, &no_core) != 0) return 1;
  const auto config = ament_index_cpp::get_package_share_directory("dogzilla_mapping");
  const auto options = cartographer_ros::LoadOptions(config + "/config", "scan_only.lua");
  auto reader = cartographer::mapping::CreateMapBuilder(std::get<0>(options).map_builder_options);
  const auto trajectories = reader->LoadStateFromFile(argv[1], true);
  const auto nodes = reader->pose_graph()->GetTrajectoryNodePoses().size();
  const auto submaps = reader->pose_graph()->GetAllSubmapPoses().size();
  if (trajectories.size() != 1 || nodes == 0 || submaps == 0) return 1;
  reader.reset();  // Finish upstream progress output before emitting the result.
  std::cout << "{\"nodes\":" << nodes << ",\"submaps\":" << submaps << "}" << std::endl;
  return 0;
}
