// Project the actual cable pieces and composite their absolute membrane voltage.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <vector>

constexpr int width = 1440, height = 800;
struct Cable { float a[3], b[3]; std::uint32_t compartment; };
static_assert(sizeof(Cable) == 28);
struct Line { float x, y, dx, dy, weight; int steps; std::uint32_t compartment; };
struct Shade { std::array<float, 3> rgb; float weight; };
static_assert(sizeof(Shade) == 16);

template <typename Plot>
void stroke(const Line& line, Plot plot) {
    for (int j = 0; j < line.steps; ++j) {
        const float t = (j + .5f) / line.steps;
        const float x = line.x + t * line.dx, y = line.y + t * line.dy;
        const int i = int(x), k = int(y), offset = k * width + i;
        const float u = x - i, v = y - k, weight = line.weight;
        plot(offset, weight * (1 - u) * (1 - v));
        plot(offset + 1, weight * u * (1 - v));
        plot(offset + width, weight * (1 - u) * v);
        plot(offset + width + 1, weight * u * v);
    }
}

int main(int argc, char** argv) {
    if (argc != 8) return 1;
    std::ifstream palette_file(argv[7], std::ios::binary | std::ios::ate);
    const auto size_bytes = palette_file.tellg();
    if (size_bytes <= 0 || size_bytes % sizeof(Shade)) return 1;
    std::vector<Shade> palette(size_bytes / sizeof(Shade));
    palette_file.seekg(0);
    if (!palette_file.read(reinterpret_cast<char*>(palette.data()), size_bytes)) return 1;
    const float minimum = std::stof(argv[6]);
    const auto compartments = std::stoul(argv[3]), offset = std::stoul(argv[4]);
    const auto bytes = compartments * sizeof(float);
    std::ifstream samples(argv[2], std::ios::binary);
    auto read = [&](std::vector<float>& row, std::size_t index) {
        samples.seekg(offset + index * bytes);
        samples.read(reinterpret_cast<char*>(row.data()), bytes);
        if (!samples) throw std::runtime_error("Invalid voltage frame");
    };
    std::vector<float> values(compartments);

    std::ifstream geometry(argv[1], std::ios::binary | std::ios::ate);
    const auto size = geometry.tellg();
    if (size <= 0 || size % sizeof(Cable)) throw std::runtime_error("Invalid cable geometry");
    geometry.seekg(0);
    std::vector<Cable> raw(size / sizeof(Cable));
    geometry.read(reinterpret_cast<char*>(raw.data()), size);
    if (!geometry) throw std::runtime_error("Could not read cable geometry");
    const float c = std::cos(.27f), s = std::sin(.27f);
    const auto project = [&](const float* p) { return c * p[0] + s * p[2]; };
    float minx = std::numeric_limits<float>::infinity(), miny = minx, maxx = -minx, maxy = -minx;
    for (const auto& edge : raw) {
        if (edge.compartment >= compartments) throw std::runtime_error("Invalid cable voltage index");
        for (const auto* point : {edge.a, edge.b}) {
            const float x = project(point), y = point[1];
            minx = std::min(minx, x); maxx = std::max(maxx, x);
            miny = std::min(miny, y); maxy = std::max(maxy, y);
        }
    }
    const float mx = (minx + maxx) / 2, my = (miny + maxy) / 2;
    const float scale = std::min((width - 55.f) / std::max(maxx - minx, 1.f),
                                 (height - 20.f) / std::max(maxy - miny, 1.f));
    std::cerr << scale << ' ' << mx << ' ' << my << ' ' << c << ' ' << s << '\n';
    std::vector<Line> lines;
    lines.reserve(raw.size());
    for (const auto& cable : raw) {
        const float x = (project(cable.a) - mx) * scale + width / 2.f;
        const float y = (cable.a[1] - my) * scale + height / 2.f;
        const float dx = (project(cable.b) - project(cable.a)) * scale;
        const float dy = (cable.b[1] - cable.a[1]) * scale;
        const float length = std::sqrt(dx * dx + dy * dy);
        const int steps = std::max(1, int(std::ceil(length)));
        lines.push_back({x, y, dx, dy, length / steps, steps, cable.compartment});
    }
    std::vector<Cable>().swap(raw);
    std::vector<float> density(width * height);
    for (const auto& line : lines)
        stroke(line, [&](int i, float weight) { density[i] += weight; });
    std::vector<std::uint8_t> pixels(width * height * 3), background(pixels.size());
    for (int i = 0; i < width * height; ++i) {
        const float d = density[i] / (density[i] + 5.f);
        const auto shade = static_cast<std::uint8_t>(19 + 24*d);
        background[3*i] = background[3*i+1] = background[3*i+2] = shade;
    }

    std::vector<Shade> activity(compartments), image(width * height);
    std::istringstream frames(argv[5]);
    for (std::string frame; std::getline(frames, frame, ',');) {
        read(values, std::stoul(frame));
        std::fill(image.begin(), image.end(), Shade{});
        for (std::size_t i = 0; i < compartments; ++i) {
            const float mv = values[i];
            const auto idx = std::clamp((mv - minimum) * 10.f, 0.f, float(palette.size() - 1));
            activity[i] = palette[std::lround(idx)];
        }
        for (const auto& line : lines) {
            const auto& shade = activity[line.compartment];
            stroke(line, [&](int i, float coverage) {
                const float weight = shade.weight * coverage;
                image[i].weight += weight;
                for (int c = 0; c < 3; ++c) image[i].rgb[c] += weight * shade.rgb[c];
            });
        }
        pixels = background;
        for (int i = 0; i < width * height; ++i) {
            const auto& shade = image[i];
            if (shade.weight == 0) continue;
            for (int c = 0; c < 3; ++c) {
                const int pos = 3*i + c;
                pixels[pos] = std::clamp((.34f * background[pos] + shade.rgb[c]) /
                                         (.34f + shade.weight), 0.f, 255.f);
            }
        }
        if (std::fwrite(pixels.data(), 1, pixels.size(), stdout) != pixels.size()) return 2;
    }
}
