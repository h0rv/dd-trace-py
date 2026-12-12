#include <echion/pipe_copy.h>
#include <gtest/gtest.h>
#include <sys/mman.h>

#include <array>
#include <cstring>
#include <thread>
#include <vector>

namespace {
ssize_t
copy(void* dest, void* source, size_t size)
{
    iovec local{ dest, size };
    iovec remote{ source, size };
    return pipe_copy(getpid(), &local, 1, &remote, 1, 0);
}
} // namespace

TEST(PipeCopy, RejectsInaccessiblePagesWithoutContaminatingLaterReads)
{
    const auto page = static_cast<size_t>(getpagesize());
    auto* source =
      static_cast<unsigned char*>(mmap(nullptr, 2 * page, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0));
    ASSERT_NE(source, MAP_FAILED);
    std::memset(source, 42, 2 * page);
    std::vector<unsigned char> dest(2 * page);
    ASSERT_EQ(mprotect(source + page, page, PROT_NONE), 0);
    EXPECT_EQ(copy(dest.data(), source + page, 1), -1);
    EXPECT_EQ(copy(dest.data(), source + page - 1, 2), -1);
    EXPECT_EQ(copy(dest.data(), source, page + 1), -1);
    ASSERT_EQ(munmap(source + page, page), 0);
    EXPECT_EQ(copy(dest.data(), source, page + 1), -1);
    std::memset(source, 17, page);
    ASSERT_EQ(copy(dest.data(), source, page), static_cast<ssize_t>(page));
    EXPECT_EQ(std::memcmp(source, dest.data(), page), 0);
    EXPECT_EQ(munmap(source, page), 0);
}

TEST(PipeCopy, ConcurrentReadersKeepMultiChunkCopiesSeparate)
{
    std::vector<std::thread> readers;
    for (int i = 0; i < 4; ++i) {
        readers.emplace_back([i]() {
            std::array<unsigned char, 2 * PIPE_BUF + 1> source{};
            std::array<unsigned char, 2 * PIPE_BUF + 1> dest{};
            for (int j = 0; j < 100; ++j) {
                source.fill(static_cast<unsigned char>(4 * j + i));
                ASSERT_EQ(copy(dest.data(), source.data(), source.size()), static_cast<ssize_t>(source.size()));
                ASSERT_EQ(dest, source);
            }
        });
    }
    for (auto& reader : readers) {
        reader.join();
    }
}
