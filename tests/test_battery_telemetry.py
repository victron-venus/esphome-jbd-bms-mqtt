"""Execute the firmware's actual collector through blackout/reconnect scenarios."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class TelemetryTests(unittest.TestCase):
    """Verify the shared collector and both producer configurations."""

    def test_current_round_completeness_freshness_and_sessions(self):
        """Execute completeness, invalid-value, expiry and session contracts in C++."""
        source = r"""
        #include "components/battery_telemetry.h"
        #include <cassert>
        #include <cstring>
        using namespace battery_telemetry;
        void fill(Snapshot &s, unsigned b, uint32_t now, int omit=-1) {
          s.begin_sample(b);
          const float values[] = {13.2f, -2.0f, 0.0f, 20.0f,
                                  3.3f, 3.3f, 3.3f, 3.3f, 2.0f};
          for (unsigned f=0; f<=STATUS; ++f)
            if (static_cast<int>(f)!=omit) s.record(b, static_cast<Field>(f), values[f], now);
        }
        void check_partial_reporting() {
          Snapshot s;
          for (unsigned b=0; b<4; ++b) {
            fill(s,b,100);
            s.record(b,SOC,80.0f,100);
          }
          auto report=s.report(100);
          assert(s.ready(100) && report.members==4 && !report.estimated);
          assert(report.pack_soc==80.0f);
          assert(std::abs(report.pack_voltage-52.8f)<0.001f);

          Snapshot percentiles;
          const float socs[] = {1.0f, 44.0f, 63.0f, 64.0f};
          for (unsigned b=0; b<4; ++b) {
            fill(percentiles,b,100);
            percentiles.record(b,SOC,socs[b],100);
            percentiles.end_sample(b);
          }
          assert(std::abs(percentiles.soc_percentile(100)-63.85f)<0.001f);
          assert(std::abs(percentiles.report(100).pack_soc-63.85f)<0.001f);

          // BMS 2 never replies during over an hour of otherwise fresh rounds.
          for (uint32_t now=5100; now<=3615100; now+=5000) {
            s.begin_round();
            for (unsigned b : {0U, 2U, 3U}) {
              fill(s,b,now);
              s.record(b,SOC,70.0f+5*b,now);
              s.end_sample(b);
            }
            report=s.report(now+10);
            assert(!s.ready(now+10) && s.valid_mask(now+10)==13);
            assert(report.members==3 && report.estimated && report.average_current==-2.0f);
            assert(std::abs(report.pack_voltage-52.8f)<0.001f);
            assert(std::abs(report.pack_power+105.6f)<0.001f);
            assert(std::abs(report.pack_soc-84.5f)<0.001f);
          }

          uint32_t now=3625100;
          s.begin_round();
          fill(s,0,now);
          s.record(0,VOLTAGE,12.0f,now);
          s.record(0,SOC,50.0f,now);
          fill(s,3,now);
          s.record(3,VOLTAGE,14.0f,now);
          s.record(3,CURRENT,-4.0f,now);
          s.record(3,SOC,90.0f,now);
          report=s.report(now);
          assert(!s.ready(now) && report.members==2 && report.estimated);
          assert(report.pack_voltage==52.0f && report.average_current==-3.0f);
          assert(report.pack_power==-160.0f && report.pack_soc==88.0f);

          s.begin_round();
          fill(s,0,now);
          s.record(0,CURRENT,0.0f,now);
          // A second BMS with an invalid cell cannot contribute its other values.
          fill(s,2,now);
          s.record(2,CELL1,NAN,now);
          report=s.report(now);
          assert(report.members==1 && report.estimated && report.pack_voltage==52.8f);
          assert(report.average_current==0.0f && report.pack_power==0.0f);
          assert(report.pack_soc==0.0f);
          report=s.report(now+Snapshot::MAX_AGE_MS);
          assert(report.members==0 && report.estimated && std::isnan(report.pack_voltage));
          assert(std::isnan(report.average_current) && std::isnan(report.pack_power));
          assert(std::isnan(report.pack_soc));
          s.begin_round();
          assert(s.report(now).members==0);
          for (unsigned b=0; b<4; ++b) fill(s,b,now);
          report=s.report(now);
          assert(s.ready(now) && report.members==4 && !report.estimated);
        }
        int main() {
          check_partial_reporting();
          Snapshot s;
          s.begin_session(0x1234, 0x5678);
          assert(!s.ready(0));
          assert(std::isnan(s.value(0,VOLTAGE)));
          assert(s.age_ms(0,0)==60000);
          assert(s.observed_age_ms(0,0)==60000);
          assert(s.seen_mask(0)==0 && s.valid_fields_mask(0)==0);
          assert(std::strcmp(s.boot_id(),"0000123400005678")==0);
          // One voltage and an MQTT connection never mean ready.
          s.begin_sample(0); s.record(0,VOLTAGE,13.2f,0);
          assert(!s.sample_ready(0,0));
          assert(s.seen_mask(0)==1 && s.valid_fields_mask(0)==1);
          assert(s.age_ms(0,30)==60000 && s.observed_age_ms(0,30)==30);
          // Every required field is independently necessary, including permissions.
          for (unsigned missing=0; missing<=STATUS; ++missing) {
            s.begin_round();
            for (unsigned b=0;b<4;++b) fill(s,b,100,b==2?missing:-1);
            assert(!s.ready(100));
          }
          s.begin_round();
          for(unsigned b=0;b<4;++b) { fill(s,b,100); s.end_sample(b); }
          assert(s.ready(100)); assert(s.valid_mask(100)==15);
          assert(s.seen_mask(0)==511 && s.valid_fields_mask(0)==511);
          assert(s.value(0,SOC)==0); // A real empty battery is valid evidence.
          assert(!s.permission(0,1)); assert(s.permission(0,2));
          assert(s.ready(60099)); assert(!s.ready(60100));
          // Late publications cannot mutate a frozen sample.
          s.record(0,VOLTAGE,0,101); assert(s.value(0,VOLTAGE)>0);
          assert(s.next_sequence()==1); assert(s.next_sequence()==2);
          // A reconnect restarts acquisition; cached complete samples cannot satisfy it.
          s.begin_round(); assert(!s.ready(200));
          fill(s,0,200); fill(s,1,200); fill(s,3,200);
          assert(!s.ready(200)); assert(s.next_sequence()==3);
          for(float invalid : {NAN, INFINITY, 0.0f, -1.0f}) {
            fill(s,2,200); s.record(2,CELL4,invalid,200);
            assert(!s.ready(200));
            assert(s.seen_mask(2)==511);
            assert(s.valid_fields_mask(2)==(511 & ~(1U<<CELL4)));
          }
          fill(s,2,200); s.record(2,STATUS,1.5f,200); assert(!s.ready(200));
          fill(s,2,200); s.record(2,SOC,101,200); assert(!s.ready(200));
          // Age uses oldest field, not the latest message; rollover is supported.
          s.begin_round(); fill(s,0,0xfffffff0U);
          assert(s.sample_ready(0,0x10)); assert(s.age_ms(0,0x10)==32);
          s.record(0,VOLTAGE,13.2f,0x10); assert(s.age_ms(0,0x10)==32);
          // Missing fields stay missing, observed fields carry their actual age.
          s.begin_round(); s.begin_sample(0);
          s.record(0,CELL1,2.1f,100); // Fresh low cell remains visible in a partial reply.
          s.record(0,TEMPERATURE,60.0f,110);
          s.record(0,STATUS,0.0f,120); // Explicit fresh veto is distinct from no status.
          assert(!s.ready(130)); assert(s.observed_age_ms(0,130)==30);
          assert(s.value(0,CELL1)==2.1f && s.value(0,TEMPERATURE)==60.0f);
          assert(std::isfinite(s.value(0,STATUS)) && !s.permission(0,1));
          assert(s.seen_mask(0)==((1U<<CELL1)|(1U<<TEMPERATURE)|(1U<<STATUS)));
          s.begin_sample(1); s.record(1,VOLTAGE,13.2f,120);
          assert(std::isnan(s.value(1,STATUS)));
          s.begin_session(1,2); assert(!s.ready(0)); assert(s.next_sequence()==1);
          assert(std::strcmp(s.boot_id(),"0000000100000002")==0);
        }
        """
        compiler = shutil.which("c++")
        self.assertIsNotNone(compiler)
        with tempfile.TemporaryDirectory() as directory:
            cpp = Path(directory) / "test.cpp"
            binary = Path(directory) / "test"
            cpp.write_text(source)
            subprocess.run(
                [
                    compiler,
                    "-std=c++17",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-fsanitize=address,undefined",
                    "-fno-omit-frame-pointer",
                    "-I",
                    str(ROOT),
                    str(cpp),
                    "-o",
                    str(binary),
                ],
                check=True,
                timeout=30,
            )
            analyzer = shutil.which("clang++")
            self.assertIsNotNone(analyzer, "Install clang++ for C++ static analysis")
            subprocess.run(
                [analyzer, "--analyze", "-std=c++17", "-Wall", "-Wextra", "-Werror",
                 "-Xanalyzer", "-analyzer-werror", "-I", str(ROOT), str(cpp)],
                cwd=directory, check=True, timeout=30,
            )
            subprocess.run([str(binary)], check=True, timeout=5)

    def test_both_chains_wire_reporting_and_publish_live_snapshots(self):
        """Require reporting entities, field callbacks and live snapshots on both chains."""

        class Loader(yaml.SafeLoader):
            pass

        Loader.add_constructor("!secret", lambda loader, node: node.value)
        Loader.add_constructor(
            "!include", lambda loader, node: loader.construct_mapping(node, deep=True)
        )
        fields = (
            "total_voltage",
            "current",
            "state_of_charge",
            "temperature_1",
            "cell_voltage_1",
            "cell_voltage_2",
            "cell_voltage_3",
            "cell_voltage_4",
            "operation_status_bitmask",
        )
        for chain in (1, 2):
            config = yaml.load(
                (ROOT / f"jbd-all-batteries{chain}.yaml").read_text(), Loader=Loader
            )
            self.assertEqual(config["mqtt"]["reboot_timeout"], "0s")
            self.assertEqual(config["wifi"]["reboot_timeout"], "0s")
            boot = config["esphome"]["on_boot"]["then"]
            self.assertFalse(
                any("wait_until" in action or "delay" in action for action in boot)
            )
            self.assertEqual(
                config["mqtt"]["on_connect"], [{"script.execute": "poll_all_bms"}]
            )
            sensors = [
                sensor
                for sensor in config["sensor"]
                if sensor["platform"] == "jbd_bms_ble"
            ]
            self.assertEqual(len(sensors), 4)
            for index, sensor in enumerate(sensors):
                for field in fields:
                    callback = sensor[field]["on_raw_value"]["then"][0]["lambda"]
                    self.assertIn(f".record({index},", callback)
                    self.assertIn(f".sample_ready({index},", callback)
            actions = config["script"][0]["then"]
            estimated = [sensor for sensor in config["binary_sensor"] if sensor.get("name") == "Estimated"]
            self.assertEqual(len(estimated), 1)
            self.assertEqual(estimated[0]["platform"], "template")
            self.assertIs(estimated[0]["trigger_on_initial_state"], True)
            prefix = config["mqtt"]["topic_prefix"]
            self.assertEqual(
                config["esphome"]["name"],
                "jbd-all-batteries" if chain == 1 else "jbd-all-batteries2",
            )
            self.assertEqual(
                config["mqtt"]["discovery_unique_id_generator"],
                "legacy" if chain == 1 else "mac",
            )
            report_fields = (
                ("voltage", "pack_voltage", f"chain{chain}_total_voltage_sensor"),
                ("power", "pack_power", f"chain{chain}_total_power_sensor"),
                ("current", "average_current", f"chain{chain}_total_current_sensor"),
                ("soc", "pack_soc", f"chain{chain}_min_soc_sensor"),
            )
            reporting = next(
                action["lambda"] for action in actions
                if ".report(millis())" in action.get("lambda", "")
            )
            self.assertIn(f'id({estimated[0]["id"]}).publish_state(report.estimated);', reporting)
            for metric, field, entity in report_fields:
                original = f"{metric}_total"
                display = next(sensor for sensor in config["sensor"] if sensor.get("name") == original)
                measured = next(
                    sensor for sensor in config["sensor"]
                    if sensor.get("state_topic") == f"{prefix}/sensor/{original}/state"
                )
                self.assertEqual(display["id"], entity)
                self.assertEqual(display["state_topic"], f"{prefix}/sensor/report_{metric}/state")
                self.assertTrue(measured["internal"])
                self.assertFalse(measured["discovery"])
                self.assertEqual(display["accuracy_decimals"], measured["accuracy_decimals"])
                self.assertNotIn("report", measured["lambda"])
                self.assertIn(f'id({measured["id"]}).update();', reporting)
                self.assertIn(
                    f"id({entity}).publish_state( "
                    f'report.estimated ? report.{field} : id({measured["id"]}).state);',
                    " ".join(reporting.split()),
                )
            publish = next(action["if"] for action in actions if "if" in action)
            self.assertEqual(publish["condition"], {"mqtt.connected": None})
            message = publish["then"][0]["mqtt.publish_json"]
            self.assertFalse(message["retain"])
            self.assertEqual(message["qos"], 0)
            for name in ("seen_mask", "valid_mask", "observed_age_ms"):
                self.assertIn(f'battery["{name}"]', message["payload"])
            self.assertIn('battery["charging"] = nullptr', message["payload"])
            self.assertIn('battery["discharging"] = nullptr', message["payload"])
            self.assertEqual(
                message["topic"], config["mqtt"]["topic_prefix"] + "/telemetry"
            )


if __name__ == "__main__":
    unittest.main()
