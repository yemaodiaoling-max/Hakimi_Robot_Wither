// Produce a timeline on a shared 16 kHz clock in a private working directory.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <iterator>
#include <locale>
#include <regex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
constexpr int sample_rate = 16000;
constexpr int max_frames = 8;

void run(const std::string& command) {
    if (std::system(command.c_str()) != 0) {
        throw std::runtime_error("ffmpeg failed");
    }
}

void little_endian(std::ostream& out, std::uint32_t value, int bytes) {
    for (int i = 0; i < bytes; ++i) {
        out.put(static_cast<char>(value & 0xff));
        value >>= 8;
    }
}

void write_audio(const std::vector<char>& pcm, int start, int end, std::ostream& manifest) {
    const int limit = std::min(end, static_cast<int>(pcm.size() / 2));
    if (start >= limit) {
        return;
    }
    const auto begin = pcm.begin() + start * 2;
    const auto finish = pcm.begin() + limit * 2;
    if (std::all_of(begin, finish, [](char byte) { return byte == 0; })) {
        return;
    }

    // Pad the end of a partially covered interval with digital silence.
    const std::string name = "speech-" + std::to_string(start) + ".wav";
    std::ofstream out(name, std::ios::binary);
    const int bytes = (end - start) * 2;
    out.write("RIFF", 4);
    little_endian(out, 36 + bytes, 4);
    out.write("WAVEfmt ", 8);
    little_endian(out, 16, 4);
    little_endian(out, 1, 2);
    little_endian(out, 1, 2);
    little_endian(out, sample_rate, 4);
    little_endian(out, sample_rate * 2, 4);
    little_endian(out, 2, 2);
    little_endian(out, 16, 2);
    out.write("data", 4);
    little_endian(out, bytes, 4);
    out.write(&*begin, (limit - start) * 2);
    const std::string padding((end - limit) * 2, '\0');
    out.write(padding.data(), padding.size());
    out.close();
    if (!out) {
        throw std::runtime_error("could not write audio interval");
    }
    manifest << "audio " << start << ' ' << end << ' ' << name << '\n';
}

std::vector<int> extract_frames(double duration, int end) {
    std::ostringstream spacing;
    spacing.imbue(std::locale::classic());
    spacing << std::fixed << std::setprecision(6) << std::clamp(duration / 5, .25, 5.);
    run("ffmpeg -nostdin -hide_banner -loglevel info -copyts -start_at_zero -i clip.mp4 "
        "-map 0:v:0 -an -filter_threads 1 -vf \"select='isnan(prev_selected_t)+"
        "gte(t-prev_selected_t," + spacing.str() + ")',"
        "scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "settb=1/16000,showinfo\" -fps_mode passthrough -frames:v " +
        std::to_string(max_frames) + " -threads 1 timeline-frame-%02d.jpg 2>timeline-ffmpeg.log");

    const std::regex timestamp(R"(\bn:\s*[0-9]+\s+pts:\s*(-?[0-9]+)\b)");
    std::vector<int> frames;
    std::ifstream log("timeline-ffmpeg.log");
    for (std::string line; std::getline(log, line) && frames.size() < max_frames;) {
        std::smatch match;
        if (!std::regex_search(line, match, timestamp)) {
            continue;
        }
        const auto ticks = std::stoll(match[1]);
        if (ticks < 0 || ticks >= end || (!frames.empty() && ticks <= frames.back())) {
            throw std::runtime_error("invalid decoded frame clock");
        }
        frames.push_back(static_cast<int>(ticks));
    }
    if (frames.empty()) {
        throw std::runtime_error("no decoded frame timestamps");
    }
    return frames;
}

std::vector<char> extract_audio(int end) {
    // Fill timestamp gaps, including a delayed audio stream's initial silence.
    // Raw PCM keeps interval boundaries sample-accurate without seeking the MP4.
    std::ostringstream duration;
    duration.imbue(std::locale::classic());
    duration << std::fixed << std::setprecision(6) << double(end) / sample_rate;
    run("ffmpeg -nostdin -hide_banner -loglevel error -copyts -start_at_zero -i clip.mp4 "
        "-map 0:a:0 -vn -filter_threads 1 -af "
        "aresample=16000:async=1:first_pts=0:min_hard_comp=0.0000625 "
        "-ac 1 -c:a pcm_s16le -t " + duration.str() + " -f s16le timeline.pcm");
    std::ifstream input("timeline.pcm", std::ios::binary);
    if (!input) {
        throw std::runtime_error("could not read audio");
    }
    return {std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
}
}

int main(int argc, char** argv) {
    try {
        if (argc != 3 || (std::string(argv[2]) != "0" && std::string(argv[2]) != "1")) {
            throw std::runtime_error("expected clip duration and audio flag");
        }
        std::size_t parsed;
        const std::string duration_arg = argv[1];
        const double duration = std::stod(duration_arg, &parsed);
        // The caller validates the picture track and includes up to one second of muxing tail.
        if (parsed != duration_arg.size() || !std::isfinite(duration) || duration <= 0 || duration > 31) {
            throw std::runtime_error("clip duration outside bounds");
        }
        const int end = static_cast<int>(std::ceil(duration * sample_rate));
        const auto frames = extract_frames(duration, end);
        const auto pcm = std::string(argv[2]) == "1" ? extract_audio(end) : std::vector<char>{};
        int previous = 0;
        for (std::size_t i = 0; i < frames.size(); ++i) {
            write_audio(pcm, previous, frames[i], std::cout);
            std::cout << "frame " << frames[i] << ' ' << "timeline-frame-"
                      << std::setw(2) << std::setfill('0') << i + 1 << ".jpg\n";
            previous = frames[i];
        }
        write_audio(pcm, previous, end, std::cout);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
