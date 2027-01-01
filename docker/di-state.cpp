// Promote fixed bytes of the lifted memory in the flattened playback loop.
#include "llvm/ADT/BitVector.h"
#include "llvm/Analysis/AliasAnalysis.h"
#include "llvm/Analysis/ScalarEvolutionExpressions.h"
#include "llvm/Analysis/ValueTracking.h"
#include "llvm/IR/IRBuilder.h"
#include "llvm/IR/InstIterator.h"
#include "llvm/IR/MDBuilder.h"
#include "llvm/IR/Verifier.h"
#include "llvm/IRReader/IRReader.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Passes/StandardInstrumentations.h"
#include "llvm/Support/CommandLine.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/SourceMgr.h"
#include <map>
#include <optional>
#include <set>

using namespace llvm;
namespace {
constexpr unsigned Size = 1 << 16;
using Sites = std::map<unsigned, SmallVector<Instruction *>>;
using Pair = std::pair<unsigned, unsigned>;

StringRef target(CallBase &C) {
  auto *F = C.getCalledFunction();
  return F ? F->getName() : StringRef();
}

// Calls join high and low bytes, or split the same word across two stores.
std::vector<Pair> pairs(const Sites &Fixed) {
  DenseMap<Value *, unsigned> Reads;
  MapVector<Value *, std::array<std::set<unsigned>, 2>> Writes;
  for (auto &[A, Uses] : Fixed)
    for (auto *I : Uses) {
      if (!I->getType()->isVoidTy())
        Reads[I] = A;
      else if (auto *C = dyn_cast<CallBase>(I->getOperand(0))) {
        auto Name = target(*C);
        if (Name == "__low" || Name == "__high")
          Writes[C->getArgOperand(0)][Name == "__high"].insert(A);
      }
    }
  MapVector<Pair, unsigned> Counts;
  for (auto &[A, Uses] : Fixed)
    for (auto *I : Uses)
      if (!I->getType()->isVoidTy())
        for (auto *U : I->users())
          if (auto *C = dyn_cast<CallBase>(U);
              C && target(*C) == "__word" && C->getArgOperand(1) == I) {
            auto H = Reads.find(C->getArgOperand(0));
            if (H != Reads.end() && H->second != A)
              ++Counts[{A, H->second}];
          }
  for (auto &[V, Parts] : Writes)
    for (auto L : Parts[0])
      for (auto H : Parts[1])
        if (L != H)
          ++Counts[{L, H}];
  std::vector<Pair> Order;
  for (auto &E : Counts)
    Order.push_back(E.first);
  llvm::stable_sort(Order, [&](Pair A, Pair B) {
    return Counts.lookup(A) > Counts.lookup(B);
  });
  return Order;
}

// The JSON header carries facts for the debug lines preserved by LLVM.
bool valid(const json::Object *Facts) {
  if (!Facts || !Facts->getObject("reach") || !Facts->getObject("stores"))
    return false;
  auto Addresses = [](const json::Array *A) {
    return A && llvm::all_of(*A, [](const json::Value &V) {
             return V.getAsUINT64().value_or(Size) < Size;
           });
  };
  for (auto &[Key, V] : *Facts->getObject("reach"))
    if (!Addresses(V.getAsArray()) || V.getAsArray()->size() != 2)
      return false;
  for (auto &[Key, V] : *Facts->getObject("stores"))
    if (!Addresses(V.getAsArray()))
      return false;
  return Addresses(Facts->getArray("done"));
}

// Each scope denotes the certified targets of one store. When LLVM coalesces
// stores in this domain, their scopes describe the union of possible targets.
using Scopes = DenseMap<MDNode *, const json::Array *>;
Scopes scopes(Module &M, const json::Object &Stores) {
  MDBuilder MD(M.getContext());
  auto *Domain = MD.createAliasScopeDomain("di.stores");
  Scopes Sets;
  for (auto &[Key, V] : Stores)
    Sets[MD.createAliasScope(Key, Domain)] = V.getAsArray();
  return Sets;
}

void prepare(Module &M, const json::Object &Stores) {
  MDBuilder MD(M.getContext());
  auto *Domain = MD.createAliasScopeDomain("di.stores");
  for (auto &F : M) {
    F.removeFnAttr(Attribute::NoInline);
    for (auto &I : instructions(F)) {
      if (auto *C = dyn_cast<CallBase>(&I))
        C->removeFnAttr(Attribute::NoInline);
      if (!isa<StoreInst>(I) || !I.getDebugLoc())
        continue;
      auto Key = std::to_string(I.getDebugLoc().getLine());
      if (Stores.getArray(Key))
        I.setMetadata(
            LLVMContext::MD_alias_scope,
            MDNode::get(M.getContext(), MD.createAliasScope(Key, Domain)));
    }
  }
}

void wrap(Function &Entry) {
  auto &C = Entry.getContext();
  auto *Main = Function::Create(FunctionType::get(Type::getVoidTy(C), false),
                                GlobalValue::ExternalLinkage, "cgen.main",
                                Entry.getParent());
  auto *Start = BasicBlock::Create(C, "start", Main);
  auto *Loop = BasicBlock::Create(C, "call", Main);
  IRBuilder<> B(Start);
  B.CreateBr(Loop);
  B.SetInsertPoint(Loop);
  SmallVector<Value *> Args;
  for (auto &A : Entry.args())
    Args.push_back(Constant::getNullValue(A.getType()));
  B.CreateCall(&Entry, Args);
  B.CreateBr(Loop);
}

void finish(Function &F) {
  for (auto &I : make_early_inc_range(instructions(F))) {
    I.setMetadata(LLVMContext::MD_alias_scope, nullptr);
    auto *C = dyn_cast<CallInst>(&I);
    if (!C)
      continue;
    auto Name = target(*C);
    if (Name != "__word" && Name != "__high" && Name != "__low")
      continue;
    IRBuilder<> B(C);
    auto *V = C->getArgOperand(0);
    if (Name == "__word") {
      auto *Hi = B.CreateShl(B.CreateZExt(V, B.getInt16Ty()), 8);
      V = B.CreateOr(Hi, B.CreateZExt(C->getArgOperand(1), B.getInt16Ty()));
    } else {
      if (Name == "__high")
        V = B.CreateLShr(V, 8);
      V = B.CreateTrunc(V, B.getInt8Ty());
    }
    C->replaceAllUsesWith(V);
    C->eraseFromParent();
  }
}

// Both arms address ordinary bytes in the flat RAM object. Exposing the two
// reads lets SSA promotion track each byte through a pointer selection.
void exposeChoices(Function &F) {
  auto *M = F.getParent()->getNamedGlobal("M");
  if (!M)
    return;
  auto Fixed = [&](Value *P) {
    int64_t A;
    return GetPointerBaseWithConstantOffset(P, A, F.getDataLayout()) == M &&
           A >= 0 && A < Size;
  };
  for (auto &I : make_early_inc_range(instructions(F))) {
    auto *L = dyn_cast<LoadInst>(&I);
    if (!L || !L->isSimple() || !L->getType()->isIntegerTy(8))
      continue;
    auto *S = dyn_cast<SelectInst>(L->getPointerOperand());
    if (!S || !Fixed(S->getTrueValue()) || !Fixed(S->getFalseValue()))
      continue;
    IRBuilder<> B(L);
    auto *T = B.CreateLoad(L->getType(), S->getTrueValue());
    auto *E = B.CreateLoad(L->getType(), S->getFalseValue());
    L->replaceAllUsesWith(B.CreateSelect(S->getCondition(), T, E));
    L->eraseFromParent();
  }
}

struct State {
  Sites Fixed;
  BitVector Blocked = BitVector(Size), Mirror = BitVector(Size);

  void scan(Function &F, ScalarEvolution &SE, AAResults &AA,
            const json::Object &Facts) {
    const auto &Stores = *Facts.getObject("stores");
    auto Sets = scopes(*F.getParent(), Stores);
    auto *M = F.getParent()->getNamedGlobal("M");
    for (auto &A : *Facts.getArray("done"))
      Blocked.set(*A.getAsInteger());
    for (auto &I : instructions(F)) {
      auto *L = dyn_cast<LoadInst>(&I);
      auto *S = dyn_cast<StoreInst>(&I);
      bool Write = S;
      const SCEV *Index = nullptr;
      if (L || S) {
        Value *P = L ? L->getPointerOperand() : S->getPointerOperand();
        auto *Object = getUnderlyingObject(P);
        if (auto *G = dyn_cast<GlobalVariable>(Object); G && G != M)
          continue;
        if (isa<AllocaInst>(Object))
          continue;
        if (L ? !L->isSimple() || !L->getType()->isIntegerTy(8)
              : !S->isSimple() ||
                    !S->getValueOperand()->getType()->isIntegerTy(8)) {
          Fixed.clear();
          return;
        }
        auto *Ptr = SE.getSCEV(P);
        if (M && SE.getPointerBase(Ptr) == SE.getSCEV(M)) {
          Index = SE.removePointerBase(Ptr);
          if (auto *K = dyn_cast<SCEVConstant>(Index);
              K && K->getAPInt().ult(Size)) {
            Fixed[K->getAPInt().getZExtValue()].push_back(&I);
            continue;
          }
        }
      } else if (auto *C = dyn_cast<CallBase>(&I)) {
        auto Name = target(*C);
        Write = Name == "__st.M.d" || Name == "io_write";
        if (!Write && Name != "io_read" &&
            !(Name.starts_with("__ld.M.") && Name.ends_with(".d"))) {
          if (M && Name != "trap" && Name != "__word" && Name != "__low" &&
              Name != "__high") {
            auto Effects = AA.getModRefInfo(C, M, LocationSize::precise(Size));
            if (isModSet(Effects)) {
              Fixed.clear();
              return;
            }
            if (isRefSet(Effects))
              Mirror.set();
          }
          continue;
        }
        Index = SE.getSCEV(C->getArgOperand(Name == "__st.M.d"));
      } else if (I.mayReadOrWriteMemory()) {
        Fixed.clear();
        return;
      } else
        continue;

      auto Key =
          std::to_string(I.getDebugLoc() ? I.getDebugLoc().getLine() : 0);
      auto *List = I.getMetadata(LLVMContext::MD_alias_scope);
      if (auto *Direct = Facts.getObject("fixed")) {
        if (auto A = Direct->getInteger(Key);
            A && *A >= 0 && *A < Size && Index &&
            (!List || llvm::all_of(
                          List->operands(),
                          [&](const MDOperand &Op) {
                            auto *Targets =
                                Sets.lookup(dyn_cast<MDNode>(Op.get()));
                            return Targets && Targets->size() == 1 &&
                                   (*Targets)[0].getAsInteger() == A;
                          }))) {
          Fixed[*A].push_back(&I);
          continue;
        }
      }
      if (Write) {
        auto Block = [&](const json::Array *Targets) {
          if (!Targets)
            return false;
          for (auto &T : *Targets)
            Blocked.set(*T.getAsInteger());
          return true;
        };
        if (List && List->getNumOperands()) {
          if (llvm::all_of(List->operands(), [&](const MDOperand &Op) {
                return Block(Sets.lookup(dyn_cast<MDNode>(Op.get())));
              }))
            continue;
        } else if (Block(Stores.getArray(Key)))
          continue;
      }
      unsigned Lo = 0, Hi = Size - 1;
      if (auto *Range = Facts.getObject("reach")->getArray(Key)) {
        Lo = *(*Range)[0].getAsInteger();
        Hi = *(*Range)[1].getAsInteger();
      }
      if (Index) {
        auto R = SE.getUnsignedRange(Index);
        if (R.getUnsignedMax().ult(Size)) {
          Lo = std::max<unsigned>(Lo, R.getUnsignedMin().getZExtValue());
          Hi = std::min<unsigned>(Hi, R.getUnsignedMax().getZExtValue());
        }
      }
      if (Lo > Hi) {
        Lo = 0;
        Hi = Size - 1;
      }
      if (Write)
        Blocked.set(Lo, Hi + 1);
      else
        Mirror.set(Lo, Hi + 1);
    }
    for (auto It = Fixed.begin(); It != Fixed.end();)
      if (Blocked[It->first])
        It = Fixed.erase(It);
      else
        ++It;
  }

  void rewrite(unsigned A, AllocaInst *Slot, unsigned Shift) {
    auto *T = Slot->getAllocatedType();
    for (auto *I : Fixed.at(A)) {
      IRBuilder<> B(I);
      bool S = I->getType()->isVoidTy();
      Value *V = S ? I->getOperand(0) : nullptr;
      if (T->isIntegerTy(16)) {
        auto *W = B.CreateLoad(T, Slot);
        if (S)
          V = B.CreateOr(B.CreateAnd(W, 0xff00u >> Shift),
                         B.CreateShl(B.CreateZExt(V, T), Shift));
        else
          V = B.CreateTrunc(B.CreateLShr(W, Shift), B.getInt8Ty());
      } else if (!S)
        V = B.CreateLoad(T, Slot);
      if (S) {
        B.CreateStore(V, Slot);
        if (Mirror[A])
          continue;
      } else
        I->replaceAllUsesWith(V);
      I->eraseFromParent();
    }
  }

  json::Array promote(Function &F) {
    json::Array Result;
    auto Make = [&](Type *T, std::string Name) {
      IRBuilder<> B(&*F.getEntryBlock().getFirstInsertionPt());
      auto *Slot = B.CreateAlloca(T, nullptr, "of." + Name);
      auto Init = F.getParent()->getOrInsertFunction("cell." + Name, T);
      cast<Function>(Init.getCallee())->setDoesNotAccessMemory();
      B.CreateStore(B.CreateCall(Init, {}, "init." + Name), Slot);
      return Slot;
    };
    for (auto [L, H] : pairs(Fixed))
      if (!Blocked[L] && !Blocked[H]) {
        auto *Slot = Make(Type::getInt16Ty(F.getContext()),
                          std::to_string(L) + "." + std::to_string(H));
        rewrite(L, Slot, 0);
        rewrite(H, Slot, 8);
        Blocked.set(L);
        Blocked.set(H);
      }
    for (auto &[A, Uses] : Fixed) {
      Result.push_back(A);
      if (!Blocked[A])
        rewrite(A, Make(Type::getInt8Ty(F.getContext()), std::to_string(A)), 0);
    }
    return Result;
  }
};
} // namespace

int main(int argc, char **argv) {
  if (argc > 1)
    cl::ParseCommandLineOptions(argc, argv);
  auto Input = MemoryBuffer::getSTDIN();
  if (!Input)
    return 1;
  auto [Header, IR] = (*Input)->getBuffer().split('\n');
  ExitOnError Check;
  auto Facts = Check(json::parse(Header));
  if (!valid(Facts.getAsObject())) {
    errs() << "di-state: invalid address facts\n";
    return 1;
  }
  LLVMContext Context;
  SMDiagnostic Error;
  auto M = parseIR(MemoryBufferRef(IR, "state"), Error, Context);
  if (!M) {
    Error.print("di-state", errs());
    return 1;
  }
  if (auto Entry = Facts.getAsObject()->getString("entry")) {
    auto *Play = M->getFunction(*Entry);
    if (!Play)
      return 1;
    prepare(*M, *Facts.getAsObject()->getObject("stores"));
    wrap(*Play);
    M->print(outs(), nullptr);
    return 0;
  }
  LoopAnalysisManager LAM;
  FunctionAnalysisManager FAM;
  CGSCCAnalysisManager CGAM;
  ModuleAnalysisManager MAM;
  PassInstrumentationCallbacks Callbacks;
  std::optional<StandardInstrumentations> Trace;
  if (argc > 1)
    Trace.emplace(Context, false).registerCallbacks(Callbacks, &MAM);
  PassBuilder PB(nullptr, PipelineTuningOptions(), std::nullopt,
                 Trace ? &Callbacks : nullptr);
  PB.registerModuleAnalyses(MAM);
  PB.registerCGSCCAnalyses(CGAM);
  PB.registerFunctionAnalyses(FAM);
  PB.registerLoopAnalyses(LAM);
  PB.crossRegisterProxies(LAM, FAM, CGAM, MAM);
  if (auto Pipeline = Facts.getAsObject()->getString("memory")) {
    FunctionPassManager PM;
    Check(PB.parsePassPipeline(PM, *Pipeline));
    for (auto &Fn : *M) {
      if (Fn.isDeclaration())
        continue;
      auto Accesses = [&] {
        return llvm::count_if(instructions(Fn), [](Instruction &I) {
          return isa<LoadInst, StoreInst>(I);
        });
      };
      // A removed access can expose forwarding or a dead store earlier in the
      // function.
      auto Before = Accesses();
      while (true) {
        PM.run(Fn, FAM);
        auto After = Accesses();
        if (!After || After >= Before)
          break;
        Before = After;
      }
    }
    if (Trace)
      Trace->getTimePasses().print();
    if (verifyModule(*M, &errs()))
      return 1;
    M->print(outs(), nullptr);
    return 0;
  }
  if (llvm::count_if(*M, [](auto &Fn) { return !Fn.isDeclaration(); }) != 1) {
    outs() << "null\n";
    return 0;
  }
  auto *F = M->getFunction("cgen.main");
  if (!F || F->empty())
    return 1;
  exposeChoices(*F);
  State Cells;
  Cells.scan(*F, FAM.getResult<ScalarEvolutionAnalysis>(*F),
             FAM.getResult<AAManager>(*F), *Facts.getAsObject());
  auto Result = Cells.promote(*F);
  bool Changed = !Result.empty();
  outs() << json::Value(std::move(Result)) << "\n";
  if (!Changed)
    finish(*F);
  M->print(outs(), nullptr);
}
