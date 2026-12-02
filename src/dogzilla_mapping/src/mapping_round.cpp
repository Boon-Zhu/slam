#include <cerrno>
#include <csignal>
#include <cstdlib>
#include <fcntl.h>
#include <sys/prctl.h>
#include <unistd.h>
#include <filesystem>
#include <memory>
#include <stdexcept>
#include <string>
#include <system_error>

#include "ament_index_cpp/get_package_share_directory.hpp"
#include "cartographer/mapping/map_builder.h"
#include "cartographer_ros/node.h"
#include "rclcpp/rclcpp.hpp"
#include "std_srvs/srv/trigger.hpp"
#include "tf2_ros/transform_listener.h"

namespace fs = std::filesystem;
using Trigger = std_srvs::srv::Trigger;

void SyncPath(const fs::path& path) {
  const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
  if (fd < 0) throw std::system_error(errno, std::generic_category(), "open for fsync");
  const int rc = ::fsync(fd);
  const int error = errno;
  ::close(fd);
  if (rc != 0) throw std::system_error(error, std::generic_category(), "fsync");
}

// SerializeStateToFile can leave partial output. Each attempt owns a private
// staging directory on the destination filesystem. Publication never replaces
// an existing round file, even if another process wins the race.
void WriteFrozen(cartographer::mapping::MapBuilderInterface& builder,
                 const fs::path& directory) {
  auto pattern = (directory / ".freeze-XXXXXX").string();
  if (!::mkdtemp(pattern.data())) {
    throw std::system_error(errno, std::generic_category(), "create staging directory");
  }
  const fs::path staging(pattern);
  const auto snapshot = staging / "map.pbstream";
  try {
    if (!builder.SerializeStateToFile(true, snapshot.string())) {
      throw std::runtime_error("Cartographer could not serialize the frozen state");
    }
    SyncPath(snapshot);
    fs::create_hard_link(snapshot, directory / "frozen.pbstream");
  } catch (...) {
    std::error_code ignored;
    fs::remove_all(staging, ignored);
    throw;
  }
  std::error_code ignored;
  fs::remove_all(staging, ignored);
}

int main(int argc, char** argv) {
  rclcpp::init(argc, argv);
  try {
    auto control = rclcpp::Node::make_shared("mapping_round");
    const auto owner_pid = control->declare_parameter<int>("owner_pid", 0);
    if (owner_pid != 0 &&
        (::prctl(PR_SET_PDEATHSIG, SIGTERM) != 0 || ::getppid() != owner_pid)) {
      throw std::runtime_error("mapping owner exited before round startup");
    }
    auto sensors = rclcpp::Node::make_shared("cartographer");
    const fs::path directory = control->declare_parameter<std::string>("round_directory", "");
    if (!directory.is_absolute()) {
      throw std::invalid_argument("round_directory must be an absolute path for this round");
    }
    const auto config = ament_index_cpp::get_package_share_directory("dogzilla_mapping");
    auto [options, trajectory] = cartographer_ros::LoadOptions(config + "/config", "scan_only.lua");
    auto tf = std::make_shared<tf2_ros::Buffer>(sensors->get_clock());
    tf2_ros::TransformListener listener(*tf);
    auto builder = cartographer::mapping::CreateMapBuilder(options.map_builder_options);
    // Cartographer ROS owns the builder until mapping is destroyed.
    auto* model = builder.get();
    cartographer_ros::Node mapping(options, std::move(builder), tf, sensors, false);
    mapping.StartTrajectoryWithDefaultTopics(trajectory);

    rclcpp::executors::SingleThreadedExecutor executor;
    executor.add_node(sensors);
    executor.add_node(control);
    enum class Phase { mapping, frozen, failed };
    Phase phase = Phase::mapping;
    bool written = false;
    auto freeze = control->create_service<Trigger>(
        "~/freeze", [&](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr reply) {
          if (phase == Phase::mapping) {
            // Serialize ingress and the cut on the same executor. Detaching the
            // sensor node also disables upstream start/write services after the cut.
            executor.remove_node(sensors);
            phase = Phase::failed;
            mapping.FinishAllTrajectories();
            mapping.RunFinalOptimization();
            if (model->pose_graph()->GetTrajectoryNodePoses().size() > 0) {
              phase = Phase::frozen;
            }
          }
          reply->success = phase == Phase::frozen;
          reply->message = reply->success ? "FROZEN" : "NO_TRAJECTORY_DATA";
        });
    auto write = control->create_service<Trigger>(
        "~/write_frozen", [&](Trigger::Request::SharedPtr, Trigger::Response::SharedPtr reply) {
          if (phase != Phase::frozen) {
            reply->message = "ROUND_NOT_FROZEN";
            return;
          }
          try {
            if (!written) {
              WriteFrozen(*model, directory);
              written = true;
            }
            // A lost directory sync may be retried after linking. Never
            // replace a previously linked file with a different attempt.
            SyncPath(directory / "frozen.pbstream");
            SyncPath(directory);
            reply->success = true;
            reply->message = "FROZEN_NATIVE_WRITTEN";
          } catch (const std::exception& e) {
            reply->message = e.what();
          }
        });
    executor.spin();
  } catch (const std::exception& e) {
    RCLCPP_ERROR(rclcpp::get_logger("mapping_round"), "%s", e.what());
    rclcpp::shutdown();
    return 1;
  }
  rclcpp::shutdown();
  return 0;
}
